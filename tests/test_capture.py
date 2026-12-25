"""Capture planning, resume, presets and clip finishing (no CS2 needed)."""

import dataclasses
import json
import math
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from cs2hd.camera import Key, Pose
from cs2hd.capture import (SPEC_CHASE, CaptureError, CaptureSettings, Record, aligned_frames, first_frame, kill_window,
                           lead_keyframes, look_commands, pending, plan_takes, read_cam_times, session_commands,
                           start_frame)
from cs2hd.shots import Failed, Shot
from cs2hd.encode import CODECS, QUALITIES, count_frames, finish_clip, hlae_output_path, hlae_preset, timecode
from cs2hd.game import Game, GameError, marker_pattern
from cs2hd.highlights import detect
from cs2hd.hlae import launch_command
from cs2hd.model import CT, Kill, Match, Player, Round, T
from cs2hd.tactical import frame_count

HAS_FFMPEG = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))


def _match():
    def kill(tick, attacker, victim):
        return Kill(tick=tick, round=1, victim=victim, victim_name=victim.upper(), victim_team=CT, attacker=attacker,
                    attacker_name=attacker.upper(), attacker_team=T, weapon="ak47")

    players = {s: Player(s, s.upper()) for s in ("t1", "c1", "c2")}
    rnd = Round(1, 0, 640, 5000, T, "bomb_exploded", {"t1": T, "c1": CT, "c2": CT})
    return Match("x.dem", "de_test", 64, "", players, [rnd], [kill(1000, "t1", "c1"), kill(1200, "t1", "c2")])


def _plan(tmp_path, settings=None, slots=None, log=None):
    match = _match()
    h = detect(match)[0]
    slots = slots if slots is not None else {h.start_tick: {"t1": 3, "c1": 7, "c2": 8}}
    return match, h, plan_takes([(1, h)], slots, settings or CaptureSettings(), tmp_path, log or (lambda m: None))


def test_settings_validation():
    s = CaptureSettings.from_dict({"fps": 120, "codec": "prores", "angles": ["killer_pov"]})
    assert (s.fps, s.codec, s.angles) == (120, "prores", ("killer_pov",))
    for bad, message in [({"codec": "avi"}, "codec"), ({"hud": "minimal"}, "hud"), ({"fps": 50}, "fps"),
                         ({"angles": []}, "empty"), ({"width": 1921}, "even"), ({"volum": 1}, "volum"),
                         ({"quality": "best"}, "quality"), ({"kill_clips": "some"}, "kill_clips"),
                         ({"kill_window": [1.0, 2.0]}, "kill_window"), ({"kill_window": [-0.1, 0.1]}, "kill_window")]:
        with pytest.raises(ValueError, match=message):
            CaptureSettings.from_dict(bad)
    drone = CaptureSettings.from_dict({"angles": ["killer_pov", "drone"]})  # recipe names are checked later
    with pytest.raises(ValueError, match="drone"):
        drone.validate(known_angles=["killer_pov", "orbit"])


def test_look_commands():
    s = CaptureSettings(hud="none", viewmodel=True, crosshair=False)
    assert look_commands(s, first_person=True) == ["cl_drawhud 0", "r_drawviewmodel 1", "crosshair 0"]
    assert "r_drawviewmodel 0" in look_commands(s, first_person=False)
    killfeed = look_commands(CaptureSettings(hud="killfeed", crosshair=True), first_person=True)
    assert killfeed[:2] == ["cl_drawhud 1", "cl_draw_only_deathnotices 1"] and "crosshair 1" in killfeed


def test_plan_has_every_angle_with_names_and_cameras(tmp_path):
    _, h, takes = _plan(tmp_path, CaptureSettings(angles=("killer_pov", "victim_pov", "chase", "tactical_2d")))
    assert [t.angle for t in takes] == ["killer_pov", "victim_pov_k1", "victim_pov_k2", "chase", "tactical_2d"]
    assert takes[0].file == tmp_path / h.id / f"{h.id}_killer_pov.mp4"
    assert takes[0].commands[:2] == ["spec_mode 1", "spec_player 3"]
    assert takes[1].commands[:2] == ["spec_mode 1", "spec_player 7"]
    assert takes[3].commands[:2] == [f"spec_mode {SPEC_CHASE}", "spec_player 3"]
    assert takes[3].camera["spec_mode"] == SPEC_CHASE and takes[1].camera["target"]["name"] == "C1"
    assert takes[4].commands == [] and not takes[4].in_game
    assert all('"' not in c for t in takes for c in t.commands)  # mirv_cmd entries cannot contain quotes


def test_plan_skips_players_without_a_slot(tmp_path):
    messages = []
    match = _match()
    h = detect(match)[0]
    _, _, takes = _plan(tmp_path, slots={h.start_tick: {"t1": 3, "c1": 7}}, log=messages.append)
    assert "victim_pov_k2" not in [t.angle for t in takes]
    assert any("C2" in m for m in messages)


def test_plan_free_cameras(tmp_path):
    match = _match()
    h = detect(match)[0]
    pose = Pose(1, 2, 3, 10, 20, 70)
    placed = {h.id: {
        "overhead": [Shot("overhead", "overhead", [Key(h.start_tick, pose), Key(h.end_tick, pose)], h.start_tick,
                          h.end_tick, info={"keys": 2})],
        "orbit": [Shot("orbit_k1", "orbit", [Key(900, pose)], 900, 1100, slow_motion=4, aligned=False),
                  Failed("orbit_k2", ["orbit: no clear circle"])],
    }}
    settings = CaptureSettings(angles=("overhead", "orbit"), crosshair=True)
    takes = plan_takes([(1, h)], {h.start_tick: {"t1": 3}}, settings, tmp_path, lambda m: None, shots=placed)
    assert [t.angle for t in takes] == ["overhead", "orbit_k1", "orbit_k2"]
    overhead, orbit, failed = takes
    assert overhead.commands[:2] == ["spec_mode 1", "spec_player 3"]  # audio follows the player
    assert "crosshair 0" in overhead.commands and "r_drawviewmodel 0" in overhead.commands
    assert overhead.camera["type"] == "free" and overhead.camera["keys"][0][1:4] == [1, 2, 3]
    assert (orbit.start_tick, orbit.end_tick, orbit.slow_motion) == (900, 1100, 4) and not orbit.camera["aligned"]
    assert failed.skip_reason == "orbit: no clear circle" and failed.keys is None


def test_free_camera_clip_is_redone_only_when_its_path_changes(tmp_path):
    match = _match()
    h = detect(match)[0]
    settings = CaptureSettings(angles=("overhead",))

    def plan(pose, info):
        shot = Shot("overhead", "overhead", [Key(h.start_tick, pose)], h.start_tick, h.end_tick, info=info)
        return plan_takes([(1, h)], {h.start_tick: {"t1": 3}}, settings, tmp_path, lambda m: None,
                          shots={h.id: {"overhead": [shot]}})

    takes = plan(Pose(1, 2, 3, 10, 20, 70), {"score": 1.0})
    takes[0].file.parent.mkdir(parents=True)
    takes[0].file.write_bytes(b"x")
    Record(match, h, 1, settings, tmp_path / h.id).update(takes[0], status="done", frames=1, sync={"skipped_frames": 15, "error_frames": 0.1})
    assert pending(match, plan(Pose(1, 2, 3, 10, 20, 70), {"score": 2.0, "note": "new"}), settings, tmp_path) == []
    moved = plan(Pose(9, 2, 3, 10, 20, 70), {"score": 1.0})
    assert pending(match, moved, settings, tmp_path) == moved


def test_plan_records_a_fallback_once_under_its_own_name(tmp_path):
    match = _match()
    h = detect(match)[0]
    pose = Pose(1, 2, 3, 10, 20, 70)

    def wide(instead_of=None):
        info = {"fallback_because": ["overhead: blocked"]} if instead_of else {}
        return Shot("wide", "wide", [Key(h.start_tick, pose)], h.start_tick, h.end_tick, info=info,
                    instead_of=instead_of)

    placed = {h.id: {"overhead": [wide(instead_of="overhead")], "wide": [wide()]}}

    def plan(angles):
        takes = plan_takes([(1, h)], {h.start_tick: {"t1": 3}}, CaptureSettings(angles=angles), tmp_path,
                           lambda m: None, shots=placed)
        return [(t.angle, bool(t.skip_reason)) for t in takes]

    # wide is also asked for: overhead is marked as replaced, the wide shot is recorded once
    assert plan(("overhead", "wide")) == [("overhead", True), ("wide", False)]
    # wide is not asked for: the fallback is still recorded, as wide
    assert plan(("overhead",)) == [("overhead", True), ("wide", False)]


def test_plan_uses_the_codec_container(tmp_path):
    _, _, takes = _plan(tmp_path, CaptureSettings(codec="prores", angles=("killer_pov",)))
    assert [t.file.suffix for t in takes] == [".mov"]


def test_resume_skips_done_clips_with_the_same_settings(tmp_path):
    settings = CaptureSettings(angles=("killer_pov", "victim_pov", "chase", "tactical_2d"))
    match, h, takes = _plan(tmp_path, settings)
    record = Record(match, h, 1, settings, tmp_path / h.id)
    takes[0].file.parent.mkdir(parents=True)
    takes[0].file.write_bytes(b"x")
    record.update(takes[0], status="done", frames=1, sync={"skipped_frames": 15, "error_frames": 0.1})
    record.update(takes[1], status="failed", error="boom")
    saved = json.loads((tmp_path / h.id / "highlight.json").read_text(encoding="utf-8"))
    assert saved["schema"] == "cs2hd.capture/1" and saved["highlight"]["id"] == h.id
    assert saved["angles"]["killer_pov"]["camera"]["slot"] == 3

    assert takes[0] not in pending(match, takes, settings, tmp_path)
    assert takes[1] in pending(match, takes, settings, tmp_path)  # failed -> retried
    other = dataclasses.replace(settings, fps=120)
    _, _, takes120 = _plan(tmp_path, other)
    assert takes120[0] in pending(match, takes120, other, tmp_path)  # different fps -> redo
    takes[0].file.unlink()
    assert takes[0] in pending(match, takes, settings, tmp_path)  # file gone -> redo


def test_timecode():
    assert timecode(190 * 64, 64, 60) == "00:03:10:00"
    assert timecode(190 * 64 + 32, 64, 60) == "00:03:10:30"
    assert timecode(3600 * 64, 64, 120) == "01:00:00:000"


def test_presets():
    for name in ("h264", "h265"):
        for q in QUALITIES:
            assert "-bf 0" in CODECS[name].video_args(q)  # frame-exact cutting needs no B-frames
    assert hlae_preset(CODECS["h264"]).endswith(" {QUOTE}{AFX_OUTPUT_FILE}{QUOTE}")
    assert hlae_output_path(CODECS["h264"]) == "{RECORD_PATH}\\{TAKE}{TAKE_NUMBER}\\video.mp4"
    assert hlae_output_path(CODECS["prores"]).endswith("\\video.mov")
    assert "-crf 16" in hlae_preset(CODECS["h264"]) and "-crf 24" in hlae_preset(CODECS["h264"], "small")
    for codec in CODECS.values():
        assert set(codec.qualities) == set(QUALITIES) and "{" not in codec.video_args("medium")


def test_launch_command(tmp_path):
    hlae = tmp_path / "HLAE.exe"
    (tmp_path / "x64").mkdir()
    (tmp_path / "x64" / "AfxHookSource2.dll").write_bytes(b"")
    cmd = launch_command(hlae, Path("cs2.exe"), "-insecure -novid", {"SteamAppId": "730"})
    assert cmd[1:5] == ["-noGui", "-noConfig", "-autoStart", "-customLoader"]
    assert cmd[cmd.index("-cmdLine") + 1] == "-insecure -novid"
    assert cmd[-2:] == ["-addEnv", "SteamAppId=730"]


def test_marker_pattern_matches_only_the_echo_line():
    pattern = re.compile(marker_pattern("CS2HD_TAKE_1"))
    assert pattern.search("noise\nCS2HD_TAKE_1\r\nmore")
    assert not pattern.search('>>> mirv_cmd addAtTick 5 "echo CS2HD_TAKE_1"')
    assert not pattern.search("CS2HD_TAKE_12")


@pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg not on PATH")
@pytest.mark.parametrize("codec", ["h264", "prores"])
def test_finish_clip_cuts_to_exact_frames_with_audio_and_timecode(tmp_path, codec):
    c = CODECS[codec]
    raw = tmp_path / f"video{c.extension}"
    wav = tmp_path / "audio.wav"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=320x180:rate=60", "-frames:v", "70",
                    *c.video_args("small", keyframes=(3, 8)).split(), str(raw)], check=True)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.9", str(wav)], check=True)
    out = tmp_path / f"clip{c.extension}"
    finish_clip("ffmpeg", raw, wav, out, c, 60, "00:03:10:00", skip=5, fps=60)
    assert count_frames("ffprobe", out) == 60
    # The clip starts with recorded frame 5, decoded exactly (a forced IDR frame for H.264).
    def gray(video, n):
        return subprocess.run(["ffmpeg", "-v", "error", "-i", str(video), "-vf", f"trim=start_frame={n}:end_frame={n + 1},"
                               "scale=64:36,format=gray", "-f", "rawvideo", "-"], capture_output=True, check=True).stdout
    first = gray(out, 0)
    diffs = [sum(abs(x - y) for x, y in zip(first, gray(raw, n))) / len(first) for n in range(3, 8)]
    assert min(range(5), key=diffs.__getitem__) == 2 and diffs[2] < 1.0
    probe = json.loads(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=codec_type:stream_tags=timecode",
                                       "-of", "json", str(out)], capture_output=True, text=True, check=True).stdout)
    kinds = [s["codec_type"] for s in probe["streams"]]
    assert "audio" in kinds and any(s.get("tags", {}).get("timecode") == "00:03:10:00" for s in probe["streams"])
    assert not list(tmp_path.glob("*.part*"))


@pytest.mark.parametrize("fps", [30, 60, 120, 240])
def test_kill_window_is_an_exact_run_of_the_highlights_frames(fps):
    match = _match()
    h = detect(match)[0]
    settings = CaptureSettings(fps=fps)
    total = frame_count(h.start_tick, h.end_tick, fps, 64)
    for hk in h.kills:
        start, end = kill_window(h, hk.kill.tick, settings, 64)
        assert h.start_tick <= start <= hk.kill.tick - 3 * 64 and min(h.end_tick, hk.kill.tick + 96) <= end <= h.end_tick
        offset = (start - h.start_tick) * fps / 64
        assert offset == int(offset) == start_frame(h, start, fps, 64)  # starts on one of the highlight's frames
        assert end - start < 4.5 * 64 + 2 * 64 // math.gcd(64, fps)  # only the window, rounded out to the grid
    # A window that reaches the highlight's end ends exactly with the full-length clips.
    start, end = kill_window(h, h.end_tick - 10, settings, 64)
    assert end == h.end_tick and start_frame(h, start, fps, 64) + aligned_frames(h, start, end, fps, 64) == total
    assert aligned_frames(h, h.start_tick, h.end_tick, fps, 64) == total


def test_plan_puts_per_kill_clips_in_their_kill_window(tmp_path):
    match = _match()
    h = detect(match)[0]
    pose = Pose(1, 2, 3, 10, 20, 70)
    placed = {h.id: {
        "victim_closeup": [Shot(f"victim_closeup_k{n}", "victim_closeup", [Key(h.start_tick, pose)], h.start_tick,
                                h.end_tick, kill_index=n) for n in (1, 2)],
        "orbit": [Shot("orbit_k1", "orbit", [Key(900, pose)], 900, 1100, slow_motion=4, aligned=False, kill_index=1)],
    }}
    slots = {h.start_tick: {"t1": 3, "c1": 7, "c2": 8}}

    def plan(**kw):
        settings = CaptureSettings(angles=("killer_pov", "victim_pov", "victim_closeup", "orbit"), **kw)
        return {t.angle: t for t in plan_takes([(1, h)], slots, settings, tmp_path, lambda m: None, shots=placed)}

    takes = plan()
    whole = (h.start_tick, h.end_tick)
    assert (takes["killer_pov"].start_tick, takes["killer_pov"].end_tick) == whole
    for n, hk in enumerate(h.kills, start=1):
        window = kill_window(h, hk.kill.tick, CaptureSettings(), 64)
        assert window != whole
        for angle in (f"victim_pov_k{n}", f"victim_closeup_k{n}"):
            assert (takes[angle].start_tick, takes[angle].end_tick) == window
        assert (takes[f"victim_closeup_k{n}"].camera["start_tick"], takes[f"victim_closeup_k{n}"].camera["end_tick"]) \
            == window
    assert (takes["orbit_k1"].start_tick, takes["orbit_k1"].end_tick) == (900, 1100)  # keeps its own slow window
    full = plan(kill_clips="full")
    assert all((t.start_tick, t.end_tick) == whole for a, t in full.items() if a != "orbit_k1")


def test_record_places_each_clip_on_the_highlight_timeline(tmp_path):
    settings = CaptureSettings(angles=("killer_pov", "victim_pov"))
    match, h, takes = _plan(tmp_path, settings)
    record = Record(match, h, 1, settings, tmp_path / h.id)
    for t in takes:
        record.update(t, status="done", frames=1, sync={"skipped_frames": 15, "error_frames": 0.1})
    angles = json.loads((tmp_path / h.id / "highlight.json").read_text(encoding="utf-8"))["angles"]
    assert angles["killer_pov"]["start_frame"] == 0
    assert angles["killer_pov"]["timecode"] == record.data["video"]["timecode"]
    k2 = angles["victim_pov_k2"]
    assert k2["start_tick"] == takes[2].start_tick and k2["start_frame"] == start_frame(h, k2["start_tick"], 60, 64) > 0
    assert k2["timecode"] == timecode(k2["start_tick"], 64, 60)


def test_resume_redoes_kill_clips_when_their_window_changes(tmp_path):
    full = CaptureSettings(angles=("killer_pov", "victim_pov"), kill_clips="full")
    match, h, takes = _plan(tmp_path, full)
    record = Record(match, h, 1, full, tmp_path / h.id)
    for t in takes:
        t.file.parent.mkdir(parents=True, exist_ok=True)
        t.file.write_bytes(b"x")
        record.update(t, status="done", frames=1, sync={"skipped_frames": 15, "error_frames": 0.1})
    # A highlight.json from before quality and per-clip ticks: still counts as done.
    data = json.loads(record.path.read_text(encoding="utf-8"))
    del data["video"]["quality"]
    for entry in data["angles"].values():
        for key in ("start_tick", "end_tick", "timecode", "start_frame"):
            entry.pop(key)
    record.path.write_text(json.dumps(data), encoding="utf-8")
    assert pending(match, takes, full, tmp_path) == []
    windowed = dataclasses.replace(full, kill_clips="window")
    _, _, now = _plan(tmp_path, windowed)
    assert [t.angle for t in pending(match, now, windowed, tmp_path)] == ["victim_pov_k1", "victim_pov_k2"]
    smaller = dataclasses.replace(full, quality="small")
    assert len(pending(match, takes, smaller, tmp_path)) == len(takes)  # other pictures: everything again
    for entry in data["angles"].values():
        entry.pop("sync")
    record.path.write_text(json.dumps(data), encoding="utf-8")
    assert len(pending(match, takes, full, tmp_path)) == len(takes)  # cut before frame times: can be frames off


def test_cam_export_and_first_frame(tmp_path):
    cam = tmp_path / "cam_main.cam"
    offset, start, fps = 2762, 97163, 60
    # Recording started 16 ticks early and its frames are 0.3 frame later than the ideal grid.
    times = [((start - 16) + (i + 1 + 0.3) * 64 / fps + offset) / 64 for i in range(40)]
    cam.write_text("advancedfx Cam\nversion 2\nchannels time xPosition yPosition zPosition xRotation yRotation zRotation fov\n"
                   "DATA\n" + "".join(f"{t:.6f} 1 2 3 0 0 0 90\n" for t in times), encoding="utf-8")
    assert read_cam_times(cam) == pytest.approx(times, abs=1e-6)
    index, error = first_frame(read_cam_times(cam), start, fps, 64, offset)
    assert index == 15 and error == pytest.approx(0.3, abs=0.01)  # 16 ticks = 15 frames at 60 fps
    assert lead_keyframes(fps, 64)[0] <= index <= lead_keyframes(fps, 64)[1]
    dropped = times[:20] + times[21:]  # one frame missing
    with pytest.raises(CaptureError, match="evenly"):
        first_frame(dropped, start, fps, 64, offset)
    # A 32-bit game clock late in a match: frame times at 240 fps come in uneven 0.12 ms steps.
    import numpy as np
    clock = [float(np.float32(t)) for t in [((start - 16) + (i + 1) * 64 / 240 + offset) / 64 for i in range(120)]]
    index, error = first_frame(clock, start, 240, 64, offset)
    assert index == 60 and abs(error) < 0.05


def test_session_registers_one_preset_per_frame_rate():
    commands = session_commands(CaptureSettings(), CODECS["h264"], 64, {60, 240})
    assert "mirv_streams record cam enabled 1" in commands
    presets = [c for c in commands if c.startswith("mirv_streams settings add ffmpeg")]
    paths = [c for c in commands if c.startswith("mirv_streams settings edit cs2hd_")]
    assert len(paths) == 2 and all(c.endswith('path "{RECORD_PATH}\\{TAKE}{TAKE_NUMBER}\\video.mp4"') for c in paths)
    assert sorted(c.split()[4] for c in presets) == ["cs2hd_240", "cs2hd_60"]
    assert "between(n,11,31)" in next(c for c in presets if "cs2hd_60 " in c)
    assert all(c.count('"') == 2 for c in presets)  # the preset is one quoted argument


def test_record_survives_a_damaged_file(tmp_path):
    settings = CaptureSettings(angles=("killer_pov", "victim_pov"))
    match, h, takes = _plan(tmp_path, settings)
    record = Record(match, h, 1, settings, tmp_path / h.id)
    for t in takes:
        t.file.parent.mkdir(parents=True, exist_ok=True)
        t.file.write_bytes(b"x")
        record.update(t, status="done", frames=1, sync={"skipped_frames": 15, "error_frames": 0.1})
    assert not list((tmp_path / h.id).glob("*.tmp"))
    # Power loss while the PC wrote the file: the size is there, the bytes are zeros.
    record.path.write_bytes(b"\0" * record.path.stat().st_size)
    messages = []
    left = pending(match, takes, settings, tmp_path, messages.append)
    assert [t.angle for t in left] == [takes[-1].angle]  # the backup is one clip behind
    assert len(messages) == 1 and "backup" in messages[0]
    # A damaged file is never copied over the good backup.
    Record(match, h, 1, settings, tmp_path / h.id).update(takes[-1], status="done", frames=1,
                                                         sync={"skipped_frames": 15, "error_frames": 0.1})
    assert pending(match, takes, settings, tmp_path, messages.append) == [] and len(messages) == 1
    record.path.write_bytes(b"\0" * 100)
    record.backup.unlink()
    assert pending(match, takes, settings, tmp_path, messages.append) == takes
    assert "recorded again" in messages[-1]
    takes[0].file.write_bytes(b"")  # an empty clip is not a finished clip
    Record(match, h, 1, settings, tmp_path / h.id).update(takes[0], status="done", frames=1,
                                                         sync={"skipped_frames": 15, "error_frames": 0.1})
    assert takes[0] in pending(match, takes, settings, tmp_path)


def test_a_failed_start_closes_the_game(monkeypatch, tmp_path):
    closed = []
    monkeypatch.setattr(Game, "start", lambda self: (_ for _ in ()).throw(GameError("the CS2 console does not answer")))
    monkeypatch.setattr(Game, "close", lambda self, grace=60: closed.append(grace))
    with pytest.raises(GameError):
        with Game(None, tmp_path / "console.log"):
            pass
    assert closed == [5]  # CS2 is not left running with -insecure
