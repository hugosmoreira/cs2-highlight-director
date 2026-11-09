"""Find the CS2 install, its demo folders, the demos in them, and the Steam account on this PC."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .platform import steam_root
from .vdf import parse_vdf

CS2_APP_ID = "730"
CS2_FOLDER = "Counter-Strike Global Offensive"


def steam_libraries(root: Path | None = None) -> list[Path]:
    root = root or steam_root()
    if root is None:
        return []
    libraries = [root]
    vdf = root / "steamapps" / "libraryfolders.vdf"
    if vdf.is_file():
        folders = parse_vdf(vdf.read_text(encoding="utf-8", errors="replace")).get("libraryfolders", {})
        for entry in folders.values():
            if isinstance(entry, dict) and "path" in entry:
                path = Path(entry["path"])
                if path not in libraries:
                    libraries.append(path)
    return libraries


def cs2_dir(root: Path | None = None) -> Path | None:
    """The 'Counter-Strike Global Offensive' install folder, or None."""
    for library in steam_libraries(root):
        candidate = library / "steamapps" / "common" / CS2_FOLDER
        if (candidate / "game" / "bin" / "win64" / "cs2.exe").is_file() or (candidate / "game" / "csgo").is_dir():
            return candidate
    return None


def default_demo_dirs(cs2: Path | None = None) -> list[Path]:
    """Where CS2 keeps demos: replays\\ for downloaded matches, csgo\\ for demos users drop in."""
    cs2 = cs2 or cs2_dir()
    if cs2 is None:
        return []
    return [d for d in (cs2 / "game" / "csgo" / "replays", cs2 / "game" / "csgo") if d.is_dir()]


@dataclass(frozen=True)
class DemoFile:
    path: Path
    size: int
    modified: datetime


def find_demos(dirs: list[Path]) -> list[DemoFile]:
    """All .dem files directly inside the given folders, newest first."""
    seen: set[Path] = set()
    demos = []
    for folder in dirs:
        for path in folder.glob("*.dem"):
            resolved = path.resolve()
            if resolved in seen or not path.is_file():
                continue
            seen.add(resolved)
            stat = path.stat()
            demos.append(DemoFile(path, stat.st_size, datetime.fromtimestamp(stat.st_mtime)))
    return sorted(demos, key=lambda d: d.modified, reverse=True)


def logged_in_steamid(root: Path | None = None) -> tuple[str, str] | None:
    """(SteamID64, persona name) of the most recent Steam login on this PC, from loginusers.vdf."""
    root = root or steam_root()
    if root is None:
        return None
    vdf = root / "config" / "loginusers.vdf"
    if not vdf.is_file():
        return None
    users = parse_vdf(vdf.read_text(encoding="utf-8", errors="replace")).get("users", {})
    for steamid, info in users.items():
        if isinstance(info, dict) and info.get("MostRecent") == "1":
            return steamid, info.get("PersonaName", "")
    return None
