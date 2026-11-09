"""Read-only access to Valve VPK archives (version 1 and 2), used to load map data from the user's CS2 install."""

from __future__ import annotations

import struct
from dataclasses import dataclass
from pathlib import Path

SIGNATURE = 0x55AA1234
EMBEDDED = 0x7FFF  # archive index of data stored in the _dir file itself


class VpkError(Exception):
    pass


@dataclass(frozen=True)
class VpkEntry:
    crc: int
    preload: bytes
    archive: int
    offset: int
    length: int


class Vpk:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.entries: dict[str, VpkEntry] = {}
        with self.path.open("rb") as f:
            data = f.read()
        signature, version = struct.unpack_from("<II", data, 0)
        if signature != SIGNATURE or version not in (1, 2):
            raise VpkError(f"{self.path.name}: not a VPK v1/v2 file")
        tree_size = struct.unpack_from("<I", data, 8)[0]
        header = 12 if version == 1 else 28
        self._data_start = header + tree_size
        self._dir_data = data
        self._read_tree(data, header, header + tree_size)

    def _read_tree(self, data: bytes, pos: int, end: int) -> None:
        def cstring() -> str:
            nonlocal pos
            stop = data.index(b"\0", pos)
            text = data[pos:stop].decode("utf-8", errors="replace")
            pos = stop + 1
            return text

        while pos < end:
            ext = cstring()
            if not ext:
                break
            while True:
                folder = cstring()
                if not folder:
                    break
                while True:
                    name = cstring()
                    if not name:
                        break
                    crc, preload_len, archive, offset, length, terminator = struct.unpack_from("<IHHIIH", data, pos)
                    pos += 18
                    if terminator != 0xFFFF:
                        raise VpkError(f"{self.path.name}: corrupt directory entry for {name}.{ext}")
                    preload = data[pos : pos + preload_len]
                    pos += preload_len
                    full = f"{name}.{ext}" if folder == " " else f"{folder}/{name}.{ext}"
                    self.entries[full.lower()] = VpkEntry(crc, preload, archive, offset, length)

    def __contains__(self, name: str) -> bool:
        return name.lower() in self.entries

    def find(self, pattern: str) -> list[str]:
        """Entry names containing pattern (case-insensitive)."""
        pattern = pattern.lower()
        return sorted(name for name in self.entries if pattern in name)

    def read(self, name: str) -> bytes:
        entry = self.entries.get(name.lower())
        if entry is None:
            raise VpkError(f"{name} not found in {self.path.name}")
        if entry.length == 0:
            return entry.preload
        if entry.archive == EMBEDDED:
            start = self._data_start + entry.offset
            return entry.preload + self._dir_data[start : start + entry.length]
        stem = self.path.name.removesuffix("_dir.vpk")
        archive = self.path.with_name(f"{stem}_{entry.archive:03d}.vpk")
        with archive.open("rb") as f:
            f.seek(entry.offset)
            return entry.preload + f.read(entry.length)
