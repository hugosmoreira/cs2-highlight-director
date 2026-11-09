"""User configuration: config.toml (ignored by git), see config.example.toml."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .capture import CaptureSettings
from .highlights import Settings

ENV_VAR = "CS2HD_CONFIG"
DEFAULT_FILE = Path("config.toml")
_STEAMID64 = re.compile(r"7656119\d{10}")


class ConfigError(Exception):
    pass


@dataclass
class Config:
    steamid64: str | None = None
    demo_dirs: list[Path] = field(default_factory=list)
    cs2_dir: Path | None = None  # overrides the Steam lookup
    ffmpeg: str | None = None  # overrides ffmpeg on PATH
    hlae: Path | None = None  # overrides the HLAE lookup
    source2viewer: Path | None = None  # overrides the Source2Viewer-CLI lookup
    recipes_dir: Path | None = None  # extra/overriding free-camera recipes (*.toml)
    highlights: Settings = field(default_factory=Settings)
    capture: CaptureSettings = field(default_factory=CaptureSettings)
    test_demo: Path | None = None
    source: Path | None = None  # the file this was read from, if any


def config_path(explicit: Path | None = None) -> Path:
    if explicit is not None:
        return explicit
    if os.environ.get(ENV_VAR):
        return Path(os.environ[ENV_VAR])
    return DEFAULT_FILE


def load_config(explicit: Path | None = None) -> Config:
    """Read the config file; a missing default file just means defaults."""
    path = config_path(explicit)
    if not path.is_file():
        if explicit is not None or os.environ.get(ENV_VAR):
            raise ConfigError(f"config file not found: {path}")
        return Config()
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path}: {e}") from e

    steamid = str(data.get("steamid64") or "").strip() or None
    if steamid is not None and not _STEAMID64.fullmatch(steamid):
        raise ConfigError(f"{path}: steamid64 must be 17 digits starting with 7656119, got {steamid!r}")
    try:
        settings = Settings.from_dict(data.get("highlights", {}))
        capture = CaptureSettings.from_dict(data.get("capture", {}))
    except (TypeError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e
    test_demo = str(data.get("dev", {}).get("test_demo") or "").strip()
    def path(key: str) -> Path | None:
        value = str(data.get(key) or "").strip()
        return Path(value) if value else None

    return Config(
        steamid64=steamid,
        demo_dirs=[Path(p) for p in data.get("demo_dirs", [])],
        cs2_dir=path("cs2_dir"),
        ffmpeg=str(data.get("ffmpeg") or "").strip() or None,
        hlae=path("hlae"),
        source2viewer=path("source2viewer"),
        recipes_dir=path("recipes_dir"),
        capture=capture,
        highlights=settings,
        test_demo=Path(test_demo) if test_demo else None,
        source=path,
    )
