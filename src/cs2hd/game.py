"""Drive CS2 through HLAE: launch, console over netcon, demo playback and tick-scheduled commands.

Verified behaviour this relies on (docs/RESEARCH.md section 10):
- netcon works on Windows only with HLAE's -afxFixNetCon; plain TCP, LF-terminated lines.
- CS2's echo prints its arguments verbatim, so markers are plain tokens.
- mirv_cmd refuses entries until a demo is playing; the engine prints 'Signon traffic "DEMO"' then.
- mirv_cmd ticks are demo ticks, the same numbers demoparser2 reports.

VAC: CS2 is always started with -insecure. Never join an online server in that session.
"""

from __future__ import annotations

import re
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .hlae import launch_command
from .platform import kill_process, process_running, window_titles

CS2_IMAGE = "cs2.exe"
HOOK_ERROR_TITLE = "Error - AfxHookSource2"  # the message box of a hook that does not fit this CS2 build


class GameError(Exception):
    pass


class NetCon:
    """CS2's TCP console: send lines, read everything the console prints."""

    def __init__(self, port: int, log_path: Path | None = None):
        self.port = port
        self.sock: socket.socket | None = None
        self.closed = False
        self._buf = ""
        self._lock = threading.Lock()
        self._log = log_path.open("a", encoding="utf-8") if log_path else None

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
            with self._lock:
                self._buf += text
            if self._log:
                self._log.write(text)
                self._log.flush()
        self.closed = True

    def send(self, line: str) -> None:
        if self.sock is None or self.closed:
            raise GameError("the CS2 console connection is closed (did the game exit or crash?)")
        if self._log:
            self._log.write(f"\n>>> {line}\n")
            self._log.flush()
        self.sock.sendall((line + "\n").encode("utf-8"))

    def mark(self) -> int:
        with self._lock:
            return len(self._buf)

    def since(self, mark: int) -> str:
        with self._lock:
            return self._buf[mark:]

    def wait_regex(self, pattern: str, timeout: float, since: int = 0) -> re.Match | None:
        compiled = re.compile(pattern)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            found = compiled.search(self.since(since))
            if found or self.closed:
                return found
            time.sleep(0.05)
        return None

    def close(self) -> None:
        if self.sock is not None:
            try:
                self.sock.close()
            except OSError:
                pass
        if self._log:
            self._log.close()
            self._log = None


def marker_pattern(marker: str) -> str:
    """A console line that is exactly the echoed marker."""
    return rf"(?m)^(?:\[[^\]\n]*\]\s*)*{re.escape(marker)}\s*$"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@dataclass
class LaunchOptions:
    hlae: Path
    cs2_exe: Path
    steam_path: Path
    config_dir: Path  # USRLOCALCSGO: CS2 keeps its config here instead of the user's own
    width: int = 1920
    height: int = 1080
    extra_args: list[str] = field(default_factory=list)


class Game:
    """One CS2 session. Use as a context manager so the game is always closed."""

    def __init__(self, options: LaunchOptions, log_path: Path):
        self.options = options
        self.log_path = log_path
        self.console: NetCon | None = None
        self._hlae: subprocess.Popen | None = None
        self._launched = False
        self._marker = 0

    # ------------------------------------------------------------------ lifecycle

    def start(self, timeout: float = 240) -> None:
        if not process_running("steam.exe"):
            raise GameError("Steam is not running - start Steam first (CS2 needs it)")
        if process_running(CS2_IMAGE):
            raise GameError("CS2 is already running - close it first (it must be started through HLAE with -insecure)")
        o = self.options
        o.config_dir.mkdir(parents=True, exist_ok=True)
        port = _free_port()
        args = [
            "-steam", "-insecure", "-novid", "-console", "-sw", "-w", str(o.width), "-h", str(o.height),
            "-netconport", str(port), "-afxFixNetCon", "-afxDisableSteamStorage", "+engine_no_focus_sleep", "0",
            *o.extra_args,
        ]
        # The same environment HLAE's own "Launch CS2" dialog sets (hlae/LaunchCs2.cs).
        env = {
            "SteamPath": str(o.steam_path), "SteamClientLaunch": "1", "SteamGameId": "730", "SteamAppId": "730",
            "SteamOverlayGameId": "730", "USRLOCALCSGO": str(o.config_dir),
        }
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._hlae = subprocess.Popen(launch_command(o.hlae, o.cs2_exe, " ".join(args), env))
        self._launched = True
        self.console = NetCon(port, self.log_path)
        if not self.console.connect(timeout):
            raise GameError(f"CS2 did not open its console port within {timeout:.0f} s "
                            f"(CS2 running: {process_running(CS2_IMAGE)}). See {self.log_path}")
        try:
            self.echo_roundtrip()
        except GameError:
            # Seen with HLAE 2.192.10 on CS2 build 2000955: the hook stops CS2 with a message box
            # ("Error - AfxHookSource2", "Problem in ...addresses.cpp:175") and the console never answers.
            if any(HOOK_ERROR_TITLE.lower() in title.lower() for title in window_titles(CS2_IMAGE)):
                raise GameError(
                    f"HLAE's hook failed inside CS2 (CS2 shows a window titled '{HOOK_ERROR_TITLE}'). CS2 has "
                    f"probably updated since this HLAE version ({self.options.hlae.parent.name}) was released: "
                    "install a newer HLAE.") from None
            raise
        mark = self.console.mark()
        self.send("mirv_streams")
        if not self.console.wait_regex(r"mirv_streams record \[", 20, mark):
            raise GameError("HLAE is not hooked into CS2 (mirv_streams unknown). CS2 may have updated: "
                            "check for a newer HLAE release.")

    def close(self, grace: int = 60) -> None:
        """Quit CS2; if it has not gone after `grace` seconds, end the process this object started."""
        console = self.console
        if console is not None and not console.closed:
            try:
                console.send("quit")
            except (GameError, OSError):
                pass
        for _ in range(grace):
            if not process_running(CS2_IMAGE):
                break
            time.sleep(1)
        if self._launched and process_running(CS2_IMAGE):
            kill_process(CS2_IMAGE)
        if console is not None:
            console.close()
        if self._hlae is not None and self._hlae.poll() is None:
            self._hlae.terminate()

    def __enter__(self) -> Game:
        try:
            self.start()
        except BaseException:
            self.close(grace=5)  # never leave a half-started CS2 (running with -insecure) behind
            raise
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    # ------------------------------------------------------------------ console

    def send(self, *lines: str) -> None:
        assert self.console is not None
        for line in lines:
            self.console.send(line)

    def new_marker(self, label: str) -> str:
        self._marker += 1
        return f"CS2HD_{label.upper()}_{self._marker}"

    def echo_roundtrip(self, timeout: float = 20) -> None:
        assert self.console is not None
        marker = self.new_marker("ping")
        mark = self.console.mark()
        self.send(f"echo {marker}")
        if not self.console.wait_regex(marker_pattern(marker), timeout, mark):
            raise GameError("the CS2 console does not answer")

    def play_demo(self, demo: Path, timeout: float = 240) -> None:
        assert self.console is not None
        if not demo.is_file():
            raise GameError(f"demo not found: {demo}")
        if not str(demo).isascii():
            raise GameError(f"CS2 cannot open demo paths with non-ASCII characters: {demo}")
        mark = self.console.mark()
        self.send(f'playdemo "{demo}"')
        failure = r"(?im:^[^\n]*(?:fail|couldn.t|cannot|unable|error)[^\n]*\.dem\b[^\n]*$)"
        found = self.console.wait_regex(rf'Signon traffic "DEMO"|{failure}', timeout, mark)
        if found is None:
            raise GameError(f"demo did not start within {timeout:.0f} s. See {self.log_path}")
        if "Signon" not in found.group(0):
            raise GameError(f"CS2 could not play the demo: {found.group(0).strip()}")
        time.sleep(3)  # let playback settle before seeking

    def game_tick_offset(self, probe_tick: int, timeout: float = 60) -> int:
        """Game tick minus demo tick, read from the engine's seek message.

        HLAE campath times are game time, i.e. (demo tick + offset) / tickrate (docs/RESEARCH.md section 12).
        """
        assert self.console is not None
        mark = self.console.mark()
        self.send(f"demo_gototick {probe_tick}", "demo_resume")
        found = self.console.wait_regex(r"skipping to demo tick (\d+) \(game tick (\d+)\)", timeout, mark)
        if found is None:
            raise GameError(f"no seek message from CS2 - cannot align camera paths. See {self.log_path}")
        return int(found.group(2)) - int(found.group(1))

    def run_schedule(self, entries: list[tuple[int, str]], seek_to: int, done_marker: str, timeout: float) -> None:
        """Run commands at exact demo ticks: clear mirv_cmd, add entries, seek, wait for done_marker's echo."""
        assert self.console is not None
        self.send("mirv_cmd clear")
        for tick, command in entries:
            if '"' in command:
                raise ValueError(f"scheduled commands cannot contain quotes: {command}")
            self.send(f'mirv_cmd addAtTick {tick} "{command}"')
        mark = self.console.mark()
        self.send(f"demo_gototick {seek_to}", "demo_resume")
        if not self.console.wait_regex(marker_pattern(done_marker), timeout, mark):
            alive = "running" if process_running(CS2_IMAGE) else "not running"
            raise GameError(f"timed out waiting for tick-scheduled marker {done_marker} (CS2 {alive}). "
                            f"See {self.log_path}")
