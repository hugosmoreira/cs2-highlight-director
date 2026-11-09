# /// script
# requires-python = ">=3.11"
# dependencies = ["demoparser2==0.42.1"]
# ///
"""Phase 0 capture spike (see docs/RESEARCH.md section 9 and 10).

Fully automated test of the proposed capture path:
HLAE custom loader -> CS2 (-insecure, netcon) -> playdemo -> three 5 s takes of the
first kill of the match, recorded by HLAE mirv_streams at a fixed fps:

  1. killer_pov       first person on the killer (spec_mode 1 + spec_player <slot>)
  2. freecam_vanilla  free camera with plain CS2 commands (cl_demo_freecam 0 + spec_goto)
  3. freecam_mirv     free camera with HLAE (mirv_input camera/position/angles), same pose

Each step is reported as PASS / FAIL / CHECK (CHECK = needs a human look at a frame).

Usage:
  uv run spike/capture_spike.py --hlae <path\\HLAE.exe> --demo <file.dem> [--dry-run]

VAC: CS2 is started with -insecure. Do not join any online server in that CS2 session.
"""

from __future__ import annotations

import argparse
import json
import math
import re
import shutil
import socket
import subprocess
import threading
import time
import winreg
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from demoparser2 import DemoParser

TICKRATE = 64
FPS = 60
TAKE_SECONDS = 5
PRE_KILL_SECONDS = 3
WIDTH, HEIGHT = 1280, 720
EYE_HEIGHT = 64.0
CHEST_HEIGHT = 40.0
REPO = Path(__file__).resolve().parent.parent
CFG_DIR = Path.home() / "AppData" / "Local" / "cs2-highlight-director" / "cs2cfg"


# --------------------------------------------------------------------------- report


@dataclass
class Step:
    name: str
    status: str  # PASS | FAIL | CHECK | INFO
    detail: str = ""


class Report:
    def __init__(self) -> None:
        self.steps: list[Step] = []

    def add(self, name: str, status: str, detail: str = "") -> None:
        self.steps.append(Step(name, status, detail))
        print(f"[{status:5}] {name}: {detail}", flush=True)

    def save(self, path: Path) -> None:
        path.write_text(json.dumps([asdict(s) for s in self.steps], indent=2), encoding="utf-8")


class SpikeError(Exception):
    """A step failed in a way that makes the following steps pointless."""


# --------------------------------------------------------------------------- environment


def find_cs2() -> tuple[Path, str]:
    """Return (cs2.exe, SteamPath) using the registry and libraryfolders.vdf."""
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as key:
        steam_path = winreg.QueryValueEx(key, "SteamPath")[0]
    steam = Path(steam_path)
    vdf = (steam / "steamapps" / "libraryfolders.vdf").read_text(encoding="utf-8", errors="replace")
    libraries = [Path(p.replace("\\\\", "\\")) for p in re.findall(r'"path"\s+"([^"]+)"', vdf)]
    for lib in [steam, *libraries]:
        exe = lib / "steamapps" / "common" / "Counter-Strike Global Offensive" / "game" / "bin" / "win64" / "cs2.exe"
        if exe.is_file():
            return exe, steam_path
    raise SpikeError("cs2.exe not found in any Steam library listed in libraryfolders.vdf")


def process_running(image: str) -> bool:
    out = subprocess.run(
        ["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"], capture_output=True, text=True, check=False
    ).stdout
    return image.lower() in out.lower()


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# --------------------------------------------------------------------------- demo


@dataclass
class Moment:
    kill_tick: int
    start_tick: int
    end_tick: int
    killer_name: str
    killer_steamid: str
    killer_slot: int
    victim_name: str
    weapon: str
    cam_pos: tuple[float, float, float]
    cam_pitch: float
    cam_yaw: float


def steamid_str(value: object) -> str:
    try:
        return str(int(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(value)


def pick_moment(demo: Path) -> Moment:
    """First kill after the last begin_new_match, plus a free-camera pose looking at the victim."""
    parser = DemoParser(str(demo))
    starts = parser.parse_event("begin_new_match")
    match_start = int(starts["tick"].max()) if len(starts) else 0
    deaths = parser.parse_event("player_death")
    deaths = deaths[
        (deaths["tick"] > match_start)
        & deaths["attacker_steamid"].notna()
        & (deaths["attacker_steamid"] != deaths["user_steamid"])
    ].sort_values("tick")
    if deaths.empty:
        raise SpikeError("no player kills after begin_new_match in this demo")
    kill = deaths.iloc[0]
    tick = int(kill["tick"])
    killer_id = steamid_str(kill["attacker_steamid"])

    ids = parser.parse_ticks(["user_id"], ticks=[tick])
    row = ids[ids["steamid"].map(steamid_str) == killer_id]
    if row.empty:
        raise SpikeError(f"killer {killer_id} not found in tick data at tick {tick}")
    slot = int(row["user_id"].iloc[0]) + 1  # CS Demo Manager: slot = (userid & 0xFF) + 1

    pos = parser.parse_ticks(["X", "Y", "Z"], ticks=[tick])
    pos["sid"] = pos["steamid"].map(steamid_str)
    k = pos[pos["sid"] == killer_id].iloc[0]
    v = pos[pos["sid"] == steamid_str(kill["user_steamid"])].iloc[0]
    eye = (float(k["X"]), float(k["Y"]), float(k["Z"]) + EYE_HEIGHT)
    chest = (float(v["X"]), float(v["Y"]), float(v["Z"]) + CHEST_HEIGHT)
    # The killer->victim line of sight was open at the kill tick, so a point on it is not inside a wall.
    cam = tuple(a + 0.8 * (b - a) for a, b in zip(eye, chest))
    cam = (cam[0], cam[1], cam[2] + 16.0)
    dx, dy, dz = (chest[i] - cam[i] for i in range(3))
    yaw = math.degrees(math.atan2(dy, dx))
    pitch = -math.degrees(math.atan2(dz, math.hypot(dx, dy)))  # Source: positive pitch looks down

    start = tick - PRE_KILL_SECONDS * TICKRATE
    return Moment(
        kill_tick=tick,
        start_tick=start,
        # The frame on which "record end" runs is still captured, so stop one tick early for exactly
        # FPS * TAKE_SECONDS frames (run 3 gave 301 frames with start + 320).
        end_tick=start + TAKE_SECONDS * TICKRATE - 1,
        killer_name=str(kill["attacker_name"]),
        killer_steamid=killer_id,
        killer_slot=slot,
        victim_name=str(kill["user_name"]),
        weapon=str(kill["weapon"]),
        cam_pos=(round(cam[0], 2), round(cam[1], 2), round(cam[2], 2)),
        cam_pitch=round(pitch, 2),
        cam_yaw=round(yaw, 2),
    )


# --------------------------------------------------------------------------- netcon


class NetCon:
    """Plain TCP console (CS2 -netconport, made to work on Windows by HLAE's -afxFixNetCon)."""

    def __init__(self, port: int, log_path: Path) -> None:
        self.port = port
        self.sock: socket.socket | None = None
        self.buf = ""
        self.closed = False
        self.lock = threading.Lock()
        self.log = log_path.open("a", encoding="utf-8")

    def connect(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                self.sock = socket.create_connection(("127.0.0.1", self.port), timeout=2)
            except OSError:
                time.sleep(1)
                continue
            self.sock.settimeout(None)
            threading.Thread(target=self._read, daemon=True).start()
            return True
        return False

    def _read(self) -> None:
        assert self.sock is not None
        while True:
            try:
                data = self.sock.recv(65536)
            except OSError:
                break
            if not data:
                break
            text = data.decode("utf-8", errors="replace")
            with self.lock:
                self.buf += text
            self.log.write(text)
            self.log.flush()
        self.closed = True

    def send(self, cmd: str) -> None:
        assert self.sock is not None
        self.log.write(f"\n>>> {cmd}\n")
        self.log.flush()
        self.sock.sendall((cmd + "\n").encode("utf-8"))

    def mark(self) -> int:
        with self.lock:
            return len(self.buf)

    def since(self, mark: int) -> str:
        with self.lock:
            return self.buf[mark:]

    def wait_regex(self, pattern: str, timeout: float, since: int = 0) -> bool:
        compiled = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if compiled.search(self.since(since)):
                return True
            if self.closed:
                return False
            time.sleep(0.1)
        return False

    def wait_marker(self, marker: str, timeout: float, since: int = 0) -> bool:
        """Wait for a line that is exactly the echo output (not a line that merely contains it)."""
        return self.wait_regex(rf"(?m)^(?:\[[^\]\n]*\]\s*)*{re.escape(marker)}\s*$", timeout, since)


# --------------------------------------------------------------------------- takes


@dataclass
class Take:
    name: str
    at_pre: list[str]  # run 1 s before recording starts
    at_pre_late: list[str]  # run 0.25 s later (after camera modes settle)
    at_end: list[str]


def build_takes(m: Moment) -> list[Take]:
    """mirv_cmd entries are quoted, so the commands in them must not contain quotes themselves."""
    x, y, z = m.cam_pos
    return [
        Take(
            "killer_pov",
            ["cl_drawhud 1", "cl_draw_only_deathnotices 1", "spec_mode 1", f"spec_player {m.killer_slot}"],
            [],
            [],
        ),
        Take(
            "freecam_vanilla",
            ["cl_drawhud 0", "cl_demo_freecam 0", f"spec_goto {x} {y} {z} {m.cam_pitch} {m.cam_yaw}"],
            [],
            ["spec_mode 1", "cl_demo_freecam 1"],
        ),
        Take(
            "freecam_mirv",
            ["cl_drawhud 0", "spec_mode 1", f"spec_player {m.killer_slot}", "mirv_input camera"],
            # MirvInput.cpp applies angles as (pitch, yaw, roll) although its help text says (pitch, roll, yaw).
            # If the frame comes out rolled 90-ish degrees, the help text order is the right one.
            [f"mirv_input position {x} {y} {z}", f"mirv_input angles {m.cam_pitch} {m.cam_yaw} 0"],
            ["mirv_input end"],
        ),
    ]


def run_take(nc: NetCon, take: Take, m: Moment, hlae_out: Path, report: Report, timeout: float) -> None:
    pre = m.start_tick - TICKRATE
    jump = pre - TICKRATE  # spec_player is ignored on the same tick as demo_gototick (CSDM)
    tag = take.name.upper()
    nc.send(f'mirv_streams record name "{(hlae_out / take.name).as_posix()}"')
    nc.send("mirv_cmd clear")
    for cmd in take.at_pre:
        nc.send(f'mirv_cmd addAtTick {pre} "{cmd}"')
    for cmd in take.at_pre_late:
        nc.send(f'mirv_cmd addAtTick {pre + 16} "{cmd}"')
    nc.send(f'mirv_cmd addAtTick {m.start_tick} "mirv_streams record start"')
    nc.send(f'mirv_cmd addAtTick {m.start_tick} "echo SPKMARK_{tag}_START"')
    nc.send(f'mirv_cmd addAtTick {m.start_tick} "demo_info"')
    nc.send(f'mirv_cmd addAtTick {m.end_tick} "mirv_streams record end"')
    nc.send(f'mirv_cmd addAtTick {m.end_tick} "echo SPKMARK_{tag}_END"')
    nc.send(f'mirv_cmd addAtTick {m.end_tick} "demo_info"')
    for cmd in take.at_end:
        nc.send(f'mirv_cmd addAtTick {m.end_tick + 8} "{cmd}"')
    mark = nc.mark()
    nc.send(f"demo_gototick {jump}")
    nc.send("demo_resume")
    if not nc.wait_marker(f"SPKMARK_{tag}_START", timeout, mark):
        raise SpikeError(f"{take.name}: record-start marker at tick {m.start_tick} never fired")
    if not nc.wait_marker(f"SPKMARK_{tag}_END", timeout, mark):
        raise SpikeError(f"{take.name}: record-end marker at tick {m.end_tick} never fired")
    report.add(f"take {take.name}", "PASS", f"start/end markers fired at ticks {m.start_tick}/{m.end_tick}")
    time.sleep(3)  # let HLAE close the ffmpeg pipe and the wav


# --------------------------------------------------------------------------- post-processing


def ffprobe_json(ffprobe: str, *args: str) -> dict:
    out = subprocess.run([ffprobe, "-v", "error", "-of", "json", *args], capture_output=True, text=True, check=False)
    return json.loads(out.stdout or "{}")


def check_take(take: str, hlae_out: Path, out: Path, ffmpeg: str, ffprobe: str, report: Report) -> None:
    folder = hlae_out / take
    videos = sorted(folder.rglob("video.mp4"))
    wavs = sorted(folder.rglob("*.wav"))
    files = [str(p.relative_to(folder)) for p in folder.rglob("*") if p.is_file()] if folder.exists() else []
    if not videos:
        report.add(f"{take} video", "FAIL", f"no video.mp4 under {folder}; files: {files[:20]}")
        return
    video = videos[0]
    info = ffprobe_json(ffprobe, "-count_frames", "-select_streams", "v:0",
                        "-show_entries", "stream=nb_read_frames,width,height,r_frame_rate", str(video))
    stream = (info.get("streams") or [{}])[0]
    frames = int(stream.get("nb_read_frames", 0))
    expected = FPS * TAKE_SECONDS
    status = "PASS" if frames == expected else "FAIL"
    report.add(f"{take} frame count", status,
               f"{frames} frames (expected {expected}), {stream.get('width')}x{stream.get('height')} "
               f"@ {stream.get('r_frame_rate')}")

    if wavs:
        wav = wavs[0]
        dur = float(ffprobe_json(ffprobe, "-show_entries", "format=duration", str(wav)).get("format", {})
                    .get("duration", 0))
        status = "PASS" if abs(dur - TAKE_SECONDS) <= 0.05 else "FAIL"
        report.add(f"{take} audio", status, f"{wav.name} is {dur:.3f} s (video {frames / FPS:.3f} s)")
        subprocess.run([ffmpeg, "-y", "-v", "error", "-i", str(video), "-i", str(wav), "-map", "0:v:0",
                        "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "320k", str(out / f"{take}.mp4")],
                       check=False)
    else:
        report.add(f"{take} audio", "FAIL", f"no .wav under {folder}; files: {files[:20]}")
        shutil.copy2(video, out / f"{take}.mp4")

    for label, sec in (("before_kill", PRE_KILL_SECONDS - 1.0), ("after_kill", PRE_KILL_SECONDS + 0.3)):
        subprocess.run([ffmpeg, "-y", "-v", "error", "-ss", f"{sec}", "-i", str(video), "-frames:v", "1",
                        str(out / f"{take}_{label}.png")], check=False)
    report.add(f"{take} frames", "CHECK", f"look at {take}_before_kill.png / {take}_after_kill.png")


# --------------------------------------------------------------------------- main


GLOBAL_SETUP = [
    "sv_cheats 1",
    "volume 1",
    "snd_mute_losefocus 0",
    "tv_listen_voice_indices 0",
    "tv_listen_voice_indices_h 0",
    "spec_show_xray 0",
    "cl_teamid_overhead_mode 0",
    "cl_hud_telemetry_frametime_show 0",
    "cl_hud_telemetry_net_misdelivery_show 0",
    "cl_hud_telemetry_ping_show 0",
    "cl_hud_telemetry_serverrecvmargin_graph_show 0",
    "cl_trueview_show_status 0",
    "r_show_build_info 0",
    "demo_timescale 1",
    "demo_ui_mode 0",  # demo controller rebuilt 2026-10-14: 0 = playback bar hidden
]


def recording_setup() -> list[str]:
    preset = "-c:v libx264 -preset veryfast -crf 18 -pix_fmt yuv420p {QUOTE}{AFX_STREAM_PATH}\\\\video.mp4{QUOTE}"
    return [
        f"mirv_streams record fps {FPS}",
        "mirv_streams record screen enabled 1",
        "mirv_streams record startMovieWav 1",
        f'mirv_streams settings add ffmpeg spikeH264 "{preset}"',
        "mirv_streams record screen settings spikeH264",
    ]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--hlae", required=True, type=Path, help="path to HLAE.exe")
    ap.add_argument("--demo", required=True, type=Path, help="path to a CS2 .dem file")
    ap.add_argument("--dry-run", action="store_true", help="print the plan without launching CS2")
    args = ap.parse_args()

    report = Report()
    out = REPO / "output" / "spike" / datetime.now().strftime("%Y%m%d-%H%M%S")
    hlae_out = out / "hlae"
    hlae_proc: subprocess.Popen | None = None
    nc: NetCon | None = None
    launched = False
    try:
        demo = args.demo.resolve()
        if not demo.is_file():
            raise SpikeError(f"demo not found: {demo}")
        hlae = args.hlae.resolve()
        hook = hlae.parent / "x64" / "AfxHookSource2.dll"
        if not hlae.is_file() or not hook.is_file():
            raise SpikeError(f"HLAE.exe or x64\\AfxHookSource2.dll missing next to {hlae}")
        ffmpeg, ffprobe = shutil.which("ffmpeg"), shutil.which("ffprobe")
        if not ffmpeg or not ffprobe:
            raise SpikeError("ffmpeg/ffprobe not on PATH")
        cs2, steam_path = find_cs2()
        report.add("find cs2", "PASS", str(cs2))

        moment = pick_moment(demo)
        report.add("pick moment", "PASS", json.dumps(asdict(moment)))
        takes = build_takes(moment)
        if args.dry_run:
            for take in takes:
                print(json.dumps(asdict(take), indent=2))
            return 0

        if not process_running("steam.exe"):
            raise SpikeError("Steam is not running - start Steam first")
        if process_running("cs2.exe"):
            raise SpikeError("CS2 is already running - close it first")

        out.mkdir(parents=True, exist_ok=True)
        CFG_DIR.mkdir(parents=True, exist_ok=True)
        (hlae.parent / "ffmpeg" / "ffmpeg.ini").write_text(f"[Ffmpeg]\nPath={ffmpeg}\n", encoding="utf-8")

        port = free_port()
        cmdline = (f"-steam -insecure -novid -console -sw -w {WIDTH} -h {HEIGHT} -netconport {port} "
                   f"-afxFixNetCon -afxDisableSteamStorage +engine_no_focus_sleep 0")
        hlae_args = [str(hlae), "-noGui", "-noConfig", "-autoStart", "-customLoader",
                     "-hookDllPath", str(hook), "-programPath", str(cs2), "-cmdLine", cmdline]
        # Same environment as HLAE's own "Launch CS2" dialog (hlae/LaunchCs2.cs), plus a separate config folder
        # so cvars changed for recording never touch the user's normal CS2 config.
        for env in (f"SteamPath={steam_path}", "SteamClientLaunch=1", "SteamGameId=730", "SteamAppId=730",
                    "SteamOverlayGameId=730", f"USRLOCALCSGO={CFG_DIR}"):
            hlae_args += ["-addEnv", env]
        (out / "launch.json").write_text(json.dumps(hlae_args, indent=2), encoding="utf-8")
        hlae_proc = subprocess.Popen(hlae_args)
        launched = True
        report.add("launch hlae", "INFO", f"netcon port {port}")

        nc = NetCon(port, out / "console.log")
        t0 = time.monotonic()
        if not nc.connect(timeout=240):
            raise SpikeError(f"netcon port {port} never accepted a connection (cs2 running: "
                             f"{process_running('cs2.exe')})")
        report.add("netcon connect", "PASS", f"after {time.monotonic() - t0:.0f} s")

        # CS2's echo prints its arguments verbatim (quotes included), so markers are plain tokens.
        mark = nc.mark()
        nc.send("echo SPKMARK_HELLO")
        if not nc.wait_marker("SPKMARK_HELLO", 20, mark):
            raise SpikeError("connected, but no console output came back over netcon")
        report.add("netcon round-trip", "PASS", "echo came back over the socket")

        # With HLAE hooked, a bare mirv_streams prints its usage text.
        mark = nc.mark()
        nc.send("mirv_streams")
        if not nc.wait_regex(r"mirv_streams record \[", 20, mark):
            raise SpikeError("mirv_streams printed no usage text - HLAE is not hooked into this CS2 build")
        report.add("hlae hooked", "PASS", "mirv_streams usage text printed")

        for cmd in GLOBAL_SETUP + recording_setup():
            nc.send(cmd)

        # mirv_cmd rejects entries until a demo is playing ("Error - Not currently playing back a demo."),
        # so wait for the engine's own signon line first.
        mark = nc.mark()
        nc.send(f'playdemo "{demo}"')
        t0 = time.monotonic()
        if not nc.wait_regex(r'Signon traffic "DEMO"', 240, mark):
            tail = nc.since(mark)[-1500:]
            raise SpikeError(f"demo never finished signon. Console tail:\n{tail}")
        report.add("playdemo", "PASS", f"demo signon after {time.monotonic() - t0:.0f} s")
        time.sleep(3)
        mark = nc.mark()
        nc.send("demo_info")
        time.sleep(1.5)
        report.add("demo_info output", "INFO", nc.since(mark).strip()[:800])

        for take in takes:
            run_take(nc, take, moment, hlae_out, report, timeout=240)

        nc.send("quit")
        for _ in range(60):
            if not process_running("cs2.exe"):
                break
            time.sleep(1)
        report.add("quit", "PASS" if not process_running("cs2.exe") else "FAIL", "cs2.exe exited")

        for take in takes:
            check_take(take.name, hlae_out, out, ffmpeg, ffprobe, report)
        return 0
    except SpikeError as e:
        report.add("spike", "FAIL", str(e))
        return 1
    finally:
        if nc is not None:
            unknown = sorted(set(re.findall(r"(?i)unknown command[^\n]*", nc.buf)))
            if unknown:
                report.add("unknown commands", "INFO", "; ".join(unknown))
        if launched and process_running("cs2.exe"):
            if nc is not None and not nc.closed:
                nc.send("quit")
                time.sleep(10)
            if process_running("cs2.exe"):
                subprocess.run(["taskkill", "/IM", "cs2.exe", "/F"], capture_output=True, check=False)
                report.add("cleanup", "INFO", "cs2.exe force-closed")
        if hlae_proc is not None and hlae_proc.poll() is None:
            hlae_proc.terminate()
        if out.exists():
            report.save(out / "report.json")
            print(f"\nOutput: {out}")


if __name__ == "__main__":
    raise SystemExit(main())
