"""Decode the Source 2 textures CS2 uses for radar images (.vtex_c, BGRA8888/RGBA8888, optionally LZ4).

Layout (see ValveResourceFormat, MIT): a resource header with blocks; the DATA block holds the
texture header and its extra data; the pixels follow the resource at its declared file size, mip
levels from smallest to largest, each LZ4-compressed when a COMPRESSED_MIP_SIZE entry exists.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

BGRA8888 = 28
RGBA8888 = 4
COMPRESSED_MIP_SIZE = 4


class VtexError(Exception):
    pass


@dataclass(frozen=True)
class Texture:
    width: int
    height: int
    rgba: bytes  # width * height * 4, row-major, top row first


def lz4_block_decompress(src: bytes, size: int) -> bytes:
    """Decompress one raw LZ4 block (no frame header) of known output size."""
    out = bytearray()
    pos, end = 0, len(src)
    while pos < end:
        token = src[pos]
        pos += 1
        literal = token >> 4
        if literal == 15:
            while True:
                extra = src[pos]
                pos += 1
                literal += extra
                if extra != 255:
                    break
        out += src[pos : pos + literal]
        pos += literal
        if pos >= end:  # the last sequence has literals only
            break
        offset = src[pos] | (src[pos + 1] << 8)
        pos += 2
        if offset == 0:
            raise VtexError("corrupt LZ4 data (zero offset)")
        match = (token & 15) + 4
        if (token & 15) == 15:
            while True:
                extra = src[pos]
                pos += 1
                match += extra
                if extra != 255:
                    break
        start = len(out) - offset
        if offset >= match:
            out += out[start : start + match]
        else:  # overlapping copy repeats the last `offset` bytes
            pattern = bytes(out[start:])
            out += (pattern * (match // offset + 1))[:match]
    if len(out) != size:
        raise VtexError(f"LZ4 output is {len(out)} bytes, expected {size}")
    return bytes(out)


def decode_vtex(data: bytes) -> Texture:
    file_size, _header_version, _version, block_offset, block_count = struct.unpack_from("<IHHII", data, 0)
    pos = 8 + block_offset
    texture_header = None
    for _ in range(block_count):
        kind = data[pos : pos + 4]
        offset, _length = struct.unpack_from("<II", data, pos + 4)
        if kind == b"DATA":
            texture_header = pos + 4 + offset
        pos += 12
    if texture_header is None:
        raise VtexError("no DATA block")

    (_v, _flags, _r0, _r1, _r2, _r3, width, height, depth, fmt, mips, _picmip) = struct.unpack_from(
        "<HH4fHHHBBI", data, texture_header
    )
    if fmt not in (BGRA8888, RGBA8888):
        raise VtexError(f"unsupported texture format {fmt} (only 8-bit RGBA/BGRA radars are handled)")
    if depth > 1:
        raise VtexError("3D textures are not supported")

    extra_pos = texture_header + 32
    extra_offset, extra_count = struct.unpack_from("<II", data, extra_pos)
    compressed: list[int] | None = None
    entry = extra_pos + extra_offset
    for i in range(extra_count):
        kind, offset, _size = struct.unpack_from("<III", data, entry + i * 12)
        if kind != COMPRESSED_MIP_SIZE:
            continue
        payload = entry + i * 12 + 4 + offset
        is_compressed, sizes_offset, count = struct.unpack_from("<III", data, payload)
        if is_compressed:
            sizes_at = payload + 4 + sizes_offset
            compressed = list(struct.unpack_from(f"<{count}i", data, sizes_at))

    raw_size = width * height * 4
    pixels = data[file_size:]
    if compressed is None:
        skip = sum((max(1, width >> m) * max(1, height >> m) * 4) for m in range(1, mips))
        mip0 = pixels[skip : skip + raw_size]
    else:  # mip levels are stored smallest first; level 0 is last
        skip = sum(compressed[1:mips])
        mip0 = lz4_block_decompress(pixels[skip : skip + compressed[0]], raw_size)
    if len(mip0) != raw_size:
        raise VtexError("texture data is truncated")
    if fmt == BGRA8888:
        swapped = bytearray(mip0)
        swapped[0::4], swapped[2::4] = mip0[2::4], mip0[0::4]
        mip0 = bytes(swapped)
    return Texture(width, height, mip0)
