"""Record highlights: one folder per highlight, one clip per angle, all covering the same ticks.

    output/<demo>/<highlight id>/
        highlight.json                  metadata, camera of every angle, status (a rerun resumes from it)
        <id>_killer_pov.mp4             first person on the highlight player
        <id>_victim_pov_k<N>.mp4        first person on the N-th victim (CS2's death cam after the death)
        <id>_chase.mp4                  third person behind the highlight player
        <id>_tactical_2d.mp4            2D map view rendered from demo data (no game)

Every clip has exactly frame_count(start, end, fps) frames, starts at the same demo tick and carries
the same timecode, so the angles line up as one multicam clip.
"""

from __future__ import annotations

import json
import shutil
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from pathlib import Path

from . import __version__
from .camera import Key, write_campath
from .encode import CODECS, Codec, EncodeError, count_frames, finish_clip, hlae_preset, timecode, video_size
from .game import Game, LaunchOptions
from .highlights import Highlight, demo_json, highlight_json
from .maps import MapData
from .model import Match
from .parse import parse_timeline
from .shots import Failed, Shot
from .tactical import RenderSettings, TacticalScene, frame_count, render_video

SCHEMA = "cs2hd.capture/1"
ANGLES = ("killer_pov", "victim_pov", "chase", "tactical_2d")  # built in; free-camera angles come from recipes
FREE_ANGLES = ("victim_closeup", "reverse", "overhead", "wide", "orbit")  # the built-in recipes
DEFAULT_ANGLES = ("killer_pov", "victim_pov", "chase", *FREE_ANGLES, "tactical_2d")
HUD_MODES = ("none", "killfeed", "full")
FPS_CHOICES = (30, 60, 120, 240)
SPEC_FIRST_PERSON = 1
SPEC_CHASE = 3  # third person following the player (docs/RESEARCH.md section 11)
PRE_ROLL_TICKS = 64  # camera commands run 1 s before recording starts
SEEK_TICKS = 128  # seek 2 s before the clip
OVERRUN_TICKS = 8  # record a little long; finish_clip cuts to the exact frame count
MIN_SEEK_TICK = 96  # ticks right after a seek to 0 can be skipped (CS Demo Manager issue #1343)

Log = Callable[[str], None]


class CaptureError(Exception):
    pass


@dataclass
class CaptureSettings:
    width: int = 1920
    height: int = 1080
    fps: int = 60
    codec: str = "h264"
    hud: str = "killfeed"  # none | killfeed | full
    viewmodel: bool = True
    crosshair: bool = False
    angles: tuple[str, ...] = DEFAULT_ANGLES
    volume: float = 1.0  # the recorded audio follows the game volume, so keep it at 1
    voice: bool = False  # players' voice chat in the audio

    @classmethod
    def from_dict(cls, data: dict) -> CaptureSettings:
        data = dict(data)
        unknown = sorted(set(data) - {f.name for f in fields(cls)})
        if unknown:
            raise ValueError(f"unknown [capture] keys: {', '.join(unknown)}")
        if "angles" in data:
            data["angles"] = tuple(data["angles"])
        settings = cls(**data)
        settings.validate()
        return settings

    def validate(self, known_angles: Iterable[str] | None = None) -> None:
        """known_angles: built-in angles plus recipe names; None skips the name check (recipes not loaded yet)."""
        if self.codec not in CODECS:
            raise ValueError(f"codec must be one of {', '.join(CODECS)}")
        if self.hud not in HUD_MODES:
            raise ValueError(f"hud must be one of {', '.join(HUD_MODES)}")
        if self.fps not in FPS_CHOICES:
            raise ValueError(f"fps must be one of {', '.join(map(str, FPS_CHOICES))}")
        if self.width < 320 or self.height < 180 or self.width % 2 or self.height % 2:
            raise ValueError("width and height must be even and at least 320x180")
        if not self.angles:
            raise ValueError("angles is empty")
        if known_angles is not None:
            known = list(dict.fromkeys(known_angles))
            bad = sorted(set(self.angles) - set(known))
            if bad:
                raise ValueError(f"unknown angles {', '.join(bad)} (known: {', '.join(known)})")
        if not 0 <= self.volume <= 1:
            raise ValueError("volume must be between 0 and 1")

    def signature(self) -> dict:
        """Everything that changes the pictures: finished clips are reused only if this matches."""
        return {"width": self.width, "height": self.height, "fps": self.fps, "codec": self.codec, "hud": self.hud,
                "viewmodel": self.viewmodel, "crosshair": self.crosshair}


@dataclass
class Take:
    highlight: Highlight
    rank: int
    angle: str  # killer_pov, victim_pov_k1, chase, overhead, orbit_k2, tactical_2d, ...
    file: Path
    camera: dict  # written to highlight.json
    commands: list[str] = field(default_factory=list)  # run 1 s before recording (in-game takes)
    keys: list[Key] | None = None  # free camera path (HLAE campath)
    linear: bool = False  # the path is dense: linear interpolation
    span: tuple[int, int] | None = None  # ticks, when not the highlight's (orbit window)
    slow_motion: int = 1  # record at fps * slow_motion
    skip_reason: str | None = None  # no usable camera spot: recorded as skipped

    @property
    def in_game(self) -> bool:
        return self.angle != "tactical_2d"

    @property
    def start_tick(self) -> int:
        return self.span[0] if self.span else self.highlight.start_tick

    @property
    def end_tick(self) -> int:
        return self.span[1] if self.span else self.highlight.end_tick


def look_commands(settings: CaptureSettings, first_person: bool) -> list[str]:
    hud = {
        "none": ["cl_drawhud 0"],
        "killfeed": ["cl_drawhud 1", "cl_draw_only_deathnotices 1"],
        "full": ["cl_drawhud 1", "cl_draw_only_deathnotices 0"],
    }[settings.hud]
    crosshair = ["crosshair 1", "cl_show_observer_crosshair 2"] if settings.crosshair and first_person \
        else ["crosshair 0"]
    return [*hud, f"r_drawviewmodel {int(settings.viewmodel and first_person)}", *crosshair]


def _free_camera(shot: Shot) -> dict:
    return {
        "type": "free",
        "recipe": shot.recipe,
        "aligned": shot.aligned,
        "slow_motion": shot.slow_motion,
        "start_tick": shot.start_tick,
        "end_tick": shot.end_tick,
        "placement": shot.info,
        "interpolation": "linear" if shot.linear else "cubic",
        # Dense paths are listed every 8th key here; the .campath.xml next to the clip has all of them.
        "keys": [[round(k.tick, 2), *(round(v, 2) for v in (k.pose.x, k.pose.y, k.pose.z, k.pose.pitch, k.pose.yaw,
                                                            k.pose.fov))]
                 for k in (shot.keys[::8] if shot.linear else shot.keys)],
        "keys_format": ["tick", "x", "y", "z", "pitch", "yaw", "fov"],
    }


def plan_takes(ranked: list[tuple[int, Highlight]], slots: dict[int, dict[str, int]], settings: CaptureSettings,
               out_root: Path, log: Log = print,
               shots: dict[str, dict[str, list[Shot | Failed]]] | None = None) -> list[Take]:
    """Every angle of every highlight. slots: tick -> SteamID64 -> spectator slot (parse.player_slots);
    shots: highlight id -> recipe name -> placed free cameras (shots.Placer)."""
    codec = CODECS[settings.codec]
    takes = []
    for rank, h in ranked:
        folder = out_root / h.id
        at_start = slots.get(h.start_tick, {})

        def take(angle: str, camera: dict, commands: list[str] | None = None, h=h, rank=rank, folder=folder,
                 **extra) -> Take:
            return Take(h, rank, angle, folder / f"{h.id}_{angle}{codec.extension}", camera, commands or [], **extra)

        def spectate(steamid: str, name: str, mode: int) -> tuple[dict, list[str]] | None:
            slot = at_start.get(steamid)
            if slot is None:
                return None
            camera = {"type": "spec_player", "spec_mode": mode, "target": {"steamid": steamid, "name": name},
                      "slot": slot}
            return camera, [f"spec_mode {mode}", f"spec_player {slot}",
                            *look_commands(settings, first_person=mode == SPEC_FIRST_PERSON)]

        player = spectate(h.player, h.player_name, SPEC_FIRST_PERSON)
        if player is None and ({"killer_pov", "chase"} & set(settings.angles)):
            log(f"{h.id}: {h.player_name} has no spectator slot at tick {h.start_tick}; skipping their POV and chase")
        if "killer_pov" in settings.angles and player:
            takes.append(take("killer_pov", *player))
        if "victim_pov" in settings.angles:
            for n, hk in enumerate(h.kills, start=1):
                victim = spectate(hk.kill.victim, hk.kill.victim_name, SPEC_FIRST_PERSON)
                if victim is None:
                    log(f"{h.id}: victim {hk.kill.victim_name} has no spectator slot; skipping victim_pov_k{n}")
                    continue
                takes.append(take(f"victim_pov_k{n}", *victim))
        if "chase" in settings.angles:
            chase = spectate(h.player, h.player_name, SPEC_CHASE)
            if chase:
                takes.append(take("chase", *chase))
        # Free cameras: the view comes from the camera path; spectating the player keeps the audio on the play.
        listen = player[1][:2] if player else []
        free_look = look_commands(settings, first_person=False)
        planned: set[str] = set()
        for name in settings.angles:
            if name in ANGLES:
                continue
            for shot in (shots or {}).get(h.id, {}).get(name, []):
                if isinstance(shot, Failed):
                    log(f"{h.id}: no camera for {shot.angle}: {'; '.join(shot.reasons)}")
                    takes.append(take(shot.angle, {"type": "free", "recipe": name}, skip_reason="; ".join(shot.reasons)))
                    continue
                if shot.instead_of:
                    why = "; ".join(shot.info.get("fallback_because", []))
                    log(f"{h.id}: no camera for {shot.instead_of} ({why}); {shot.angle} covers it")
                    takes.append(take(shot.instead_of, {"type": "free", "recipe": name, "replaced_by": shot.angle},
                                      skip_reason=f"{why}; replaced by {shot.angle}"))
                    if shot.recipe in settings.angles:
                        continue  # recorded once, as its own angle
                if shot.angle in planned:
                    continue
                planned.add(shot.angle)
                takes.append(take(shot.angle, _free_camera(shot), [*listen, *free_look], keys=shot.keys,
                                  span=(shot.start_tick, shot.end_tick), slow_motion=shot.slow_motion,
                                  linear=shot.linear))
        if "tactical_2d" in settings.angles:
            takes.append(take("tactical_2d", {"type": "tactical_2d"}))
    return takes


class Record:
    """A highlight's highlight.json: read on start (resume), rewritten after every take."""

    def __init__(self, match: Match, highlight: Highlight, rank: int, settings: CaptureSettings, folder: Path):
        self.path = folder / "highlight.json"
        tr = match.tickrate
        frames = frame_count(highlight.start_tick, highlight.end_tick, settings.fps, tr)
        fresh = {
            "schema": SCHEMA,
            "generator": f"cs2hd {__version__}",
            "demo": demo_json(match),
            "highlight": highlight_json(highlight, rank, tr),
            "video": {
                **settings.signature(),
                "frames": frames,
                "start_tick": highlight.start_tick,
                "end_tick": highlight.end_tick,
                "timecode": timecode(highlight.start_tick, tr, settings.fps),
            },
            "angles": {},
        }
        old = self._load()
        same = old is not None and {k: old.get("video", {}).get(k) for k in fresh["video"]} == fresh["video"]
        fresh["angles"] = old.get("angles", {}) if same else {}
        self.data = fresh

    def _load(self) -> dict | None:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None

    def done(self, take: Take) -> bool:
        entry = self.data["angles"].get(take.angle, {})
        if entry.get("status") != "done" or not take.file.is_file():
            return False
        if take.keys is None:
            return True
        # A free camera placed differently now (new recipe values, new map data) is recorded again. Only what
        # changes the picture counts, not the notes about how the spot was found.
        old, new = entry.get("camera", {}), json.loads(json.dumps(take.camera))
        return all(old.get(k) == new.get(k) for k in ("keys", "start_tick", "end_tick", "slow_motion")) \
            and old.get("interpolation", "cubic") == new["interpolation"]

    def update(self, take: Take, **info) -> None:
        self.data["angles"][take.angle] = {
            "file": take.file.name,
            "camera": take.camera,
            "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            **info,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)


@dataclass
class Tools:
    ffmpeg: str
    ffprobe: str
    launch: LaunchOptions | None = None  # needed for in-game angles
    map_data: MapData | None = None  # needed for tactical_2d


def session_commands(settings: CaptureSettings, codec: Codec) -> list[str]:
    """Sent once per CS2 session, before the demo starts (demo_ui_mode only applies to the next playdemo)."""
    voice = "-1" if settings.voice else "0"
    return [
        "sv_cheats 1", f"volume {settings.volume}", "snd_mute_losefocus 0", f"tv_listen_voice_indices {voice}",
        f"tv_listen_voice_indices_h {voice}", "spec_show_xray 0", "cl_teamid_overhead_mode 0", "demo_ui_mode 0",
        "demo_timescale 1", "r_show_build_info 0", "cl_trueview_show_status 0", "cl_hud_telemetry_frametime_show 0",
        "cl_hud_telemetry_net_misdelivery_show 0", "cl_hud_telemetry_ping_show 0",
        "cl_hud_telemetry_serverrecvmargin_graph_show 0",
        "mirv_streams record screen enabled 1", "mirv_streams record startMovieWav 1",
        f"mirv_streams record fps {settings.fps}", f'mirv_streams settings add ffmpeg cs2hd "{hlae_preset(codec)}"',
        "mirv_streams record screen settings cs2hd",
    ]


def _check_clip(tools: Tools, take: Take, frames: int, settings: CaptureSettings, log: Log) -> dict:
    final = count_frames(tools.ffprobe, take.file)
    if final != frames:
        raise CaptureError(f"{take.file.name} has {final} frames, expected {frames}")
    width, height = video_size(tools.ffprobe, take.file)
    if (width, height) != (settings.width, settings.height):
        log(f"  note: recorded at {width}x{height}, not {settings.width}x{settings.height} "
            "(CS2 limits its window to the primary monitor)")
    return {"frames": final, "size": [width, height]}


def _record(game: Game, take: Take, match: Match, settings: CaptureSettings, tools: Tools, work: Path,
            keep_raw: bool, log: Log, tick_offset: int | None) -> dict:
    h = take.highlight
    tr = match.tickrate
    codec = CODECS[settings.codec]
    start, end = take.start_tick, take.end_tick
    fps = settings.fps * take.slow_motion
    raw = (work / h.id / take.angle).resolve()  # HLAE resolves relative paths from the game folder
    shutil.rmtree(raw, ignore_errors=True)
    seek = max(MIN_SEEK_TICK, start - SEEK_TICKS)
    pre = min(max(seek + 16, start - PRE_ROLL_TICKS), start - 1)
    stop = end + OVERRUN_TICKS
    marker = game.new_marker("take")
    entries = [(pre, c) for c in take.commands]
    if take.keys:
        if tick_offset is None:
            raise CaptureError("camera paths need the demo's game tick offset")
        campath = take.file.with_name(take.file.stem + ".campath.xml")  # kept: usable with HLAE on this demo
        write_campath(campath, take.keys, lambda tick: (tick + tick_offset) / tr, take.linear)
        game.send("mirv_campath clear", f'mirv_campath load "{campath.resolve().as_posix()}"')
        entries += [(pre + 8, "mirv_campath enabled 1"), (stop + 2, "mirv_campath enabled 0")]
    entries += [(start, "mirv_streams record start"), (stop, "mirv_streams record end"), (stop, f"echo {marker}")]
    game.send(f'mirv_streams record name "{raw.as_posix()}"', f"mirv_streams record fps {fps}")
    try:
        game.run_schedule(entries, seek_to=seek, done_marker=marker,
                          timeout=90 + 8 * take.slow_motion * (stop - seek) / tr)
    finally:
        game.send(f"mirv_streams record fps {settings.fps}", "mirv_campath enabled 0")
    time.sleep(1.5)  # HLAE closes the ffmpeg pipe and the WAV after record end

    take_dirs = sorted(raw.glob("take*"))
    video = next(take_dirs[-1].glob(f"video{codec.extension}"), None) if take_dirs else None
    if video is None:
        raise CaptureError(f"HLAE wrote no video for {take.angle} (see the CS2 console log)")
    audio = next(take_dirs[-1].glob("*.wav"), None)
    frames = frame_count(start, end, fps, tr)
    recorded = count_frames(tools.ffprobe, video)
    if recorded < frames:
        raise CaptureError(f"{take.angle}: recorded {recorded} frames, need {frames}")
    finish_clip(tools.ffmpeg, video, audio, take.file, codec, frames, timecode(start, tr, fps))
    info = _check_clip(tools, take, frames, settings, log)
    if audio is None:
        log("  note: no game audio was recorded")
    if not keep_raw:
        shutil.rmtree(raw, ignore_errors=True)
    return {**info, "audio": audio is not None, "fps": fps}


def _render_2d(take: Take, match: Match, demo: Path, settings: CaptureSettings, tools: Tools, log: Log) -> dict:
    if tools.map_data is None:
        raise CaptureError("no map data for the 2D view")
    h = take.highlight
    codec = CODECS[settings.codec]
    timeline = parse_timeline(demo, h.start_tick, h.end_tick)
    scene = TacticalScene(match, h, timeline, tools.map_data, RenderSettings(settings.width, settings.height, settings.fps))
    tmp = take.file.with_name(take.file.stem + ".part" + take.file.suffix)
    render_video(scene, tmp, tools.ffmpeg, codec.video_args.split(), timecode(h.start_tick, match.tickrate, settings.fps))
    tmp.replace(take.file)
    return {**_check_clip(tools, take, scene.n_frames, settings, log), "audio": False}


def pending(match: Match, takes: list[Take], settings: CaptureSettings, out_root: Path) -> list[Take]:
    """The takes not finished yet with these settings (a rerun resumes here)."""
    records = {t.highlight.id: Record(match, t.highlight, t.rank, settings, out_root / t.highlight.id) for t in takes}
    return [t for t in takes if not records[t.highlight.id].done(t)]


def capture(match: Match, demo: Path, takes: list[Take], settings: CaptureSettings, tools: Tools, out_root: Path,
            *, force: bool = False, keep_raw: bool = False, log: Log = print) -> dict[str, int]:
    """Make every take that is not already done (all of them with force). Returns counts: done, skipped, failed."""
    out_root = out_root.resolve()
    records: dict[str, Record] = {}
    for t in takes:
        if t.highlight.id not in records:
            records[t.highlight.id] = Record(match, t.highlight, t.rank, settings, out_root / t.highlight.id)
    for t in takes:
        if t.skip_reason:
            stale = [p for p in (t.file, t.file.with_name(t.file.stem + ".campath.xml")) if p.is_file()]
            for p in stale:  # made by an earlier placement that no longer applies
                p.unlink()
            if stale:
                log(f"{t.highlight.id}: removed the older {t.angle} clip (no camera spot with the current recipe)")
            records[t.highlight.id].update(t, status="skipped", reason=t.skip_reason)
    takes = [t for t in takes if not t.skip_reason]
    todo = takes if force else [t for t in takes if not records[t.highlight.id].done(t)]
    counts = {"done": 0, "skipped": len(takes) - len(todo), "failed": 0}
    if counts["skipped"]:
        log(f"{counts['skipped']} clip(s) already done, skipping (use --force to redo)")

    def run(t: Take, index: int, make: Callable[[], dict]) -> None:
        log(f"[{index}/{len(todo)}] {t.file.name}")
        started = time.perf_counter()
        try:
            info = make()
        except (CaptureError, EncodeError) as e:
            records[t.highlight.id].update(t, status="failed", error=str(e))
            counts["failed"] += 1
            log(f"  FAILED: {e}")
            return
        records[t.highlight.id].update(t, status="done", **info)
        counts["done"] += 1
        log(f"  done: {info['frames']} frames in {time.perf_counter() - started:.0f} s")

    offline = [t for t in todo if not t.in_game]
    in_game = sorted((t for t in todo if t.in_game), key=lambda t: (t.start_tick, t.angle))
    for i, t in enumerate(offline, start=1):
        run(t, i, lambda t=t: _render_2d(t, match, demo, settings, tools, log))
    if in_game:
        if tools.launch is None:
            raise CaptureError("in-game angles need CS2 and HLAE")
        work = out_root / ".work"
        with Game(tools.launch, out_root / "cs2-console.log") as game:
            game.send(*session_commands(settings, CODECS[settings.codec]))
            game.play_demo(demo)
            offset = None
            if any(t.keys for t in in_game):
                offset = game.game_tick_offset(max(MIN_SEEK_TICK, in_game[0].start_tick - SEEK_TICKS))
                log(f"camera paths: game tick = demo tick + {offset}")
            for i, t in enumerate(in_game, start=len(offline) + 1):
                run(t, i, lambda t=t: _record(game, t, match, settings, tools, work, keep_raw, log, offset))
        if not keep_raw:
            shutil.rmtree(work, ignore_errors=True)
    return counts
