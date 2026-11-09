"""Map data read from the user's CS2 install at runtime: radar images and the world -> radar transform.

Nothing here is bundled with the project. Radars are decoded once per CS2 build and cached as PNG
in the per-user cache folder.
"""

from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass
from pathlib import Path

from .vdf import parse_vdf
from .vpk import Vpk, VpkError
from .vtex import VtexError, decode_vtex

RADAR_SIZE = 1024  # every CS2 radar texture is 1024x1024; overview scale assumes that


class MapDataError(Exception):
    pass


@dataclass(frozen=True)
class Level:
    name: str  # "default" or e.g. "lower"; the radar image is <map>_radar or <map>_<name>_radar
    alt_min: float
    alt_max: float


@dataclass(frozen=True)
class Overview:
    map_name: str
    pos_x: float  # world coordinate of the radar's top-left corner
    pos_y: float
    scale: float  # world units per radar pixel
    levels: tuple[Level, ...]

    def to_radar(self, x: float, y: float) -> tuple[float, float]:
        return (x - self.pos_x) / self.scale, (self.pos_y - y) / self.scale

    def level_for(self, z: float) -> str:
        for level in self.levels:
            if level.alt_min <= z < level.alt_max:
                return level.name
        return "default"


def parse_overview(text: str, map_name: str) -> Overview:
    root = parse_vdf(text)
    data = root.get(map_name) or next((v for v in root.values() if isinstance(v, dict)), None)
    if not data:
        raise MapDataError(f"overview for {map_name} has no data")
    try:
        pos_x, pos_y, scale = float(data["pos_x"]), float(data["pos_y"]), float(data["scale"])
    except (KeyError, ValueError) as e:
        raise MapDataError(f"overview for {map_name} lacks pos_x/pos_y/scale") from e
    levels = []
    for name, section in (data.get("verticalsections") or {}).items():
        if isinstance(section, dict):
            levels.append(Level(name, float(section.get("AltitudeMin", -math.inf)),
                                float(section.get("AltitudeMax", math.inf))))
    return Overview(map_name, pos_x, pos_y, scale, tuple(levels) or (Level("default", -math.inf, math.inf),))


def write_png(path: Path, width: int, height: int, rgba: bytes) -> None:
    """Minimal RGBA PNG writer (standard library only)."""
    stride = width * 4
    raw = b"".join(b"\0" + rgba[y * stride : (y + 1) * stride] for y in range(height))

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)

    png = (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0))
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )
    tmp = path.with_suffix(".tmp")
    tmp.write_bytes(png)
    tmp.replace(path)


def cs2_build(cs2: Path) -> str:
    inf = cs2 / "game" / "csgo" / "steam.inf"
    if inf.is_file():
        for line in inf.read_text(encoding="utf-8", errors="replace").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "ClientVersion":
                return value.strip()
    return "unknown"


@dataclass(frozen=True)
class MapData:
    overview: Overview
    radars: dict[str, Path]  # level name -> cached PNG


def load_map(map_name: str, cs2: Path, cache: Path) -> MapData:
    """Overview + radar PNGs for map_name, decoding radars from pak01_dir.vpk on first use."""
    pak_path = cs2 / "game" / "csgo" / "pak01_dir.vpk"
    if not pak_path.is_file():
        raise MapDataError(f"CS2 data not found: {pak_path}")
    folder = cache / "radar" / cs2_build(cs2)
    overview_file = folder / f"{map_name}.txt"
    pak: Vpk | None = None
    try:
        if not overview_file.is_file():
            pak = Vpk(pak_path)
            folder.mkdir(parents=True, exist_ok=True)
            overview_file.write_bytes(pak.read(f"resource/overviews/{map_name}.txt"))
        overview = parse_overview(overview_file.read_text(encoding="utf-8", errors="replace"), map_name)
        radars = {}
        for level in overview.levels:
            image = map_name if level.name == "default" else f"{map_name}_{level.name}"
            png = folder / f"{image}_radar.png"
            if not png.is_file():
                pak = pak or Vpk(pak_path)
                texture = decode_vtex(pak.read(f"panorama/images/overheadmaps/{image}_radar_psd.vtex_c"))
                write_png(png, texture.width, texture.height, texture.rgba)
            radars[level.name] = png
    except (VpkError, VtexError) as e:
        raise MapDataError(f"no usable radar for {map_name} in this CS2 install: {e}") from e
    return MapData(overview, radars)
