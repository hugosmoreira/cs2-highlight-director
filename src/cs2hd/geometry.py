"""Map collision geometry for camera placement.

The collision mesh is exported from the user's own CS2 install with Source2Viewer-CLI (MIT,
ValveResourceFormat) once per CS2 build and map, filtered to what blocks sight, and cached as .npz.
Queries use a uniform 3D grid and two-sided ray/triangle tests (Moller-Trumbore), so a point sealed
inside a wall can never "see" anything.

The exported glTF keeps Source coordinates in its vertex data (its nodes only add a Y-up/metre matrix),
so vertices are used as they are, in Hammer units with Z up.
"""

from __future__ import annotations

import json
import re
import shutil
import struct
import subprocess
from pathlib import Path

import numpy as np

from .platform import app_dir

CELL = 128.0  # grid cell size in world units
EPS = 1e-6


class GeometryError(Exception):
    pass


def blocks_sight(mesh_name: str) -> bool:
    """Physics groups that a camera cannot see through: drop clips, glass and fences."""
    name = mesh_name.lower()
    if "clip" in name or "passbullets" in name:
        return False
    return not name.endswith(("glass", "chainlink"))


def read_glb_triangles(path: Path) -> tuple[np.ndarray, dict[str, int]]:
    """All triangles of meshes that block sight, as (N, 3, 3) float32, plus triangle counts per mesh."""
    data = path.read_bytes()
    magic, _version, _length = struct.unpack_from("<4sII", data, 0)
    if magic != b"glTF":
        raise GeometryError(f"{path.name} is not a GLB file")
    json_len = struct.unpack_from("<I", data, 12)[0]
    doc = json.loads(data[20 : 20 + json_len])
    bin_start = 20 + json_len + 8
    views, accessors = doc["bufferViews"], doc["accessors"]

    def read(index: int) -> np.ndarray:
        acc = accessors[index]
        view = views[acc["bufferView"]]
        dtype = {5126: np.float32, 5125: np.uint32, 5123: np.uint16}[acc["componentType"]]
        width = {"VEC3": 3, "SCALAR": 1}[acc["type"]]
        start = bin_start + view.get("byteOffset", 0) + acc.get("byteOffset", 0)
        stride = view.get("byteStride", 0)
        if stride and stride != width * np.dtype(dtype).itemsize:
            raw = np.frombuffer(data, dtype=np.uint8, count=stride * acc["count"], offset=start)
            return np.ascontiguousarray(raw.reshape(acc["count"], stride)[:, : width * np.dtype(dtype).itemsize]
                                        ).view(dtype).reshape(acc["count"], width)
        return np.frombuffer(data, dtype=dtype, count=acc["count"] * width, offset=start).reshape(acc["count"], width)

    parts, counts = [], {}
    for mesh in doc.get("meshes", []):
        name = mesh.get("name", "")
        if not blocks_sight(name):
            continue
        for prim in mesh["primitives"]:
            if prim.get("mode", 4) != 4:  # triangles only
                continue
            positions = read(prim["attributes"]["POSITION"])
            indices = read(prim["indices"]).ravel() if "indices" in prim else np.arange(len(positions))
            tris = positions[indices[: len(indices) // 3 * 3]].reshape(-1, 3, 3)
            parts.append(tris.astype(np.float32))
            counts[name] = counts.get(name, 0) + len(tris)
    if not parts:
        raise GeometryError(f"{path.name} has no blocking collision triangles")
    return np.concatenate(parts), counts


class Geometry:
    """Blocking triangles with a uniform grid for segment queries."""

    def __init__(self, triangles: np.ndarray, cell: float = CELL):
        tris = np.asarray(triangles, dtype=np.float64)
        self.triangle_count = len(tris)
        self.v0 = tris[:, 0]
        self.e1 = tris[:, 1] - tris[:, 0]
        self.e2 = tris[:, 2] - tris[:, 0]
        self.cell = cell
        lo, hi = tris.min(axis=1), tris.max(axis=1)
        self.origin = lo.min(axis=0) - cell
        self.bounds = (lo.min(axis=0), hi.max(axis=0))
        i0 = np.floor((lo - self.origin) / cell).astype(np.int64)
        i1 = np.floor((hi - self.origin) / cell).astype(np.int64)
        self.dims = i1.max(axis=0) + 2
        span = i1 - i0 + 1
        per_tri = span.prod(axis=1)
        tri_ids = np.repeat(np.arange(len(tris)), per_tri)
        local = np.arange(per_tri.sum()) - np.repeat(np.cumsum(per_tri) - per_tri, per_tri)
        sx, sy = np.repeat(span[:, 0], per_tri), np.repeat(span[:, 1], per_tri)
        cx = np.repeat(i0[:, 0], per_tri) + local % sx
        cy = np.repeat(i0[:, 1], per_tri) + (local // sx) % sy
        cz = np.repeat(i0[:, 2], per_tri) + local // (sx * sy)
        keys = (cz * self.dims[1] + cy) * self.dims[0] + cx
        order = np.argsort(keys, kind="stable")
        keys, self._ids = keys[order], tri_ids[order]
        self._keys, self._starts = np.unique(keys, return_index=True)
        self._ends = np.append(self._starts[1:], len(keys))

    @classmethod
    def load(cls, path: Path) -> Geometry:
        with np.load(path) as data:
            return cls(data["triangles"])

    # ------------------------------------------------------------------ queries

    def _cells(self, a: np.ndarray, b: np.ndarray) -> list[int]:
        """Grid cells the segment a->b passes through (3D DDA)."""
        o = (a - self.origin) / self.cell
        d = (b - a) / self.cell
        idx = np.floor(o).astype(np.int64)
        last = np.floor(o + d).astype(np.int64)
        step = np.sign(d).astype(np.int64)
        with np.errstate(divide="ignore", invalid="ignore"):
            t_delta = np.where(d != 0, np.abs(1.0 / d), np.inf)
            frac = np.where(d > 0, idx + 1 - o, o - idx)
            t_max = np.where(d != 0, frac * t_delta, np.inf)
        dims = self.dims
        cells = []
        for _ in range(int(np.abs(last - idx).sum()) + 1):
            if np.all(idx >= 0) and np.all(idx < dims):
                cells.append(int((idx[2] * dims[1] + idx[1]) * dims[0] + idx[0]))
            if np.array_equal(idx, last):
                break
            axis = int(np.argmin(t_max))
            if t_max[axis] > 1.0:
                break
            idx[axis] += step[axis]
            t_max[axis] += t_delta[axis]
        return cells

    def first_hit(self, a, b) -> float | None:
        """Fraction (0..1) along a->b of the first triangle hit, or None if the segment is clear."""
        a, b = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
        cells = np.array(self._cells(a, b), dtype=np.int64)
        if len(cells) == 0:
            return None
        pos = np.minimum(np.searchsorted(self._keys, cells), len(self._keys) - 1)
        pos = pos[self._keys[pos] == cells]  # cells that contain triangles
        if len(pos) == 0:
            return None
        ids = np.unique(np.concatenate([self._ids[s:e] for s, e in zip(self._starts[pos], self._ends[pos])]))
        v0, e1, e2 = self.v0[ids], self.e1[ids], self.e2[ids]
        d = b - a
        p = np.cross(d, e2)
        det = np.einsum("ij,ij->i", e1, p)
        ok = np.abs(det) > EPS
        inv = np.where(ok, 1.0 / np.where(ok, det, 1.0), 0.0)
        s = a - v0
        u = np.einsum("ij,ij->i", s, p) * inv
        q = np.cross(s, e1)
        v = (q @ d) * inv
        t = np.einsum("ij,ij->i", e2, q) * inv
        hit = ok & (u >= 0) & (v >= 0) & (u + v <= 1) & (t > EPS) & (t < 1 - EPS)
        return float(t[hit].min()) if hit.any() else None

    def visible(self, a, b) -> bool:
        return self.first_hit(a, b) is None

    def clearance(self, p, radius: float) -> bool:
        """No geometry within `radius` along the 14 axis and diagonal directions (camera not touching a wall)."""
        p = np.asarray(p, dtype=np.float64)
        for direction in _DIRECTIONS:
            if self.first_hit(p, p + direction * radius) is not None:
                return False
        return True

    def distance(self, p, direction, max_distance: float) -> float | None:
        """Distance to the first hit from p along direction, or None within max_distance."""
        p = np.asarray(p, dtype=np.float64)
        d = np.asarray(direction, dtype=np.float64)
        d = d / np.linalg.norm(d)
        hit = self.first_hit(p, p + d * max_distance)
        return None if hit is None else hit * max_distance


_DIRECTIONS = np.array(
    [[1, 0, 0], [-1, 0, 0], [0, 1, 0], [0, -1, 0], [0, 0, 1], [0, 0, -1]]
    + [[x, y, z] for x in (-1, 1) for y in (-1, 1) for z in (-1, 1)],
    dtype=np.float64,
)
_DIRECTIONS /= np.linalg.norm(_DIRECTIONS, axis=1)[:, None]


# ---------------------------------------------------------------------- Source2Viewer-CLI


def find_source2viewer(configured: Path | None = None) -> Path:
    if configured is not None:
        if configured.is_file():
            return configured
        raise GeometryError(f"Source2Viewer-CLI not found at {configured} (source2viewer in config.toml)")
    managed = app_dir() / "tools" / "source2viewer-cli"
    found = sorted(managed.glob("*/Source2Viewer-CLI.exe"),
                   key=lambda p: tuple(int(n) for n in re.findall(r"\d+", p.parent.name)), reverse=True)
    if found:
        return found[0]
    raise GeometryError(
        "Source2Viewer-CLI not found (needed once per CS2 update to read map collision for free cameras). "
        "Download cli-windows-x64.zip from https://github.com/ValveResourceFormat/ValveResourceFormat/releases "
        "and set source2viewer = '<folder>\\Source2Viewer-CLI.exe' in config.toml."
    )


def load_geometry(map_name: str, cs2: Path, cache: Path, build: str, source2viewer: Path | None = None) -> Geometry:
    """Blocking collision of map_name, exported from the CS2 install on first use and cached per build."""
    npz = cache / "geometry" / build / f"{map_name}.npz"
    if not npz.is_file():
        vpk = cs2 / "game" / "csgo" / "maps" / f"{map_name}.vpk"
        if not vpk.is_file():
            raise GeometryError(f"map file not found: {vpk}")
        work = npz.parent / f".export_{map_name}"
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        cmd = [str(find_source2viewer(source2viewer)), "-i", str(vpk), "-f", f"maps/{map_name}/world_physics.vmdl_c",
               "-o", str(work), "-d", "--gltf_export_format", "glb"]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        glbs = sorted(work.rglob("*.glb"), key=lambda p: p.stat().st_size, reverse=True)  # the physics mesh
        glb = glbs[0] if glbs else None
        if result.returncode != 0 or glb is None or glb.stat().st_size < 1024:
            raise GeometryError(f"Source2Viewer-CLI could not export {map_name}: {(result.stderr or result.stdout)[-500:]}")
        triangles, _ = read_glb_triangles(glb)
        np.savez_compressed(npz, triangles=triangles)
        shutil.rmtree(work, ignore_errors=True)
    return Geometry.load(npz)
