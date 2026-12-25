"""OS-specific lookups. Only this package knows where each platform keeps Steam and caches."""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR = "cs2-highlight-director"


def app_dir() -> Path:
    """Per-user data folder (HLAE copy, CS2's sandboxed config, caches), never inside the repository."""
    if sys.platform == "win32":
        return Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP_DIR
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP_DIR


def cache_dir() -> Path:
    """Decoded radar images and other rebuildable data."""
    return app_dir() / "cache"


def process_running(image: str) -> bool:
    """Whether a process with this executable name (e.g. 'cs2.exe') is running."""
    import subprocess

    if sys.platform == "win32":
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image}", "/NH"], capture_output=True, text=True,
                             check=False).stdout
        return image.lower() in out.lower()
    return subprocess.run(["pgrep", "-x", image], capture_output=True, check=False).returncode == 0


def window_titles(image: str) -> list[str]:
    """Titles of the main windows of the processes with this executable name (Windows only; else empty)."""
    import csv
    import subprocess

    if sys.platform != "win32":
        return []
    out = subprocess.run(["tasklist", "/V", "/FI", f"IMAGENAME eq {image}", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True, check=False).stdout
    return [row[-1] for row in csv.reader(out.splitlines()) if len(row) > 1 and row[0].lower() == image.lower()]


def kill_process(image: str) -> None:
    import subprocess

    if sys.platform == "win32":
        subprocess.run(["taskkill", "/IM", image, "/F"], capture_output=True, check=False)
    else:
        subprocess.run(["pkill", "-x", image], capture_output=True, check=False)


def steam_root() -> Path | None:
    """The Steam installation folder, or None if it cannot be found."""
    if sys.platform == "win32":
        from .windows import steam_root_from_registry

        return steam_root_from_registry()
    for candidate in (Path.home() / ".steam" / "steam", Path.home() / ".local" / "share" / "Steam"):
        if candidate.is_dir():
            return candidate
    return None
