"""Windows: Steam's location comes from the registry."""

from __future__ import annotations

import winreg
from pathlib import Path

_KEYS = (
    (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
    (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
)


def steam_root_from_registry() -> Path | None:
    for hive, subkey, value in _KEYS:
        try:
            with winreg.OpenKey(hive, subkey) as key:
                path = Path(winreg.QueryValueEx(key, value)[0])
        except OSError:
            continue
        if path.is_dir():
            return path
    return None
