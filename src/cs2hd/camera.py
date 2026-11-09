"""Camera poses and smooth camera paths, written as HLAE campath XML.

Angles follow CS2: pitch positive looks down, yaw 0 = +X, 90 = +Y. In HLAE campath files rx is roll,
ry pitch and rz yaw (shared/CamPath.cpp). Paths are always written with `hold`, because HLAE does not
extrapolate: outside the first/last key it would fall back to the spectator view.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from xml.sax.saxutils import quoteattr

Vec = tuple[float, float, float]


@dataclass(frozen=True)
class Pose:
    x: float
    y: float
    z: float
    pitch: float
    yaw: float
    fov: float = 90.0

    @property
    def pos(self) -> Vec:
        return self.x, self.y, self.z


@dataclass(frozen=True)
class Key:
    tick: float
    pose: Pose


def look_at(frm: Sequence[float], to: Sequence[float]) -> tuple[float, float]:
    """(pitch, yaw) in degrees for a camera at frm looking at to."""
    dx, dy, dz = to[0] - frm[0], to[1] - frm[1], to[2] - frm[2]
    return -math.degrees(math.atan2(dz, math.hypot(dx, dy))), math.degrees(math.atan2(dy, dx))


def pose_looking_at(frm: Sequence[float], to: Sequence[float], fov: float) -> Pose:
    pitch, yaw = look_at(frm, to)
    return Pose(frm[0], frm[1], frm[2], pitch, yaw, fov)


def angle_diff(a: float, b: float) -> float:
    """b - a wrapped to (-180, 180]."""
    return (b - a + 180.0) % 360.0 - 180.0


def unwrap(angles: Sequence[float]) -> list[float]:
    """Make consecutive angles continuous (no 179 -> -179 jumps) so they can be smoothed."""
    out = [angles[0]] if angles else []
    for a in angles[1:]:
        out.append(out[-1] + angle_diff(out[-1], a))
    return out


def smooth(values: Sequence[float], window: int) -> list[float]:
    """Centred moving average; the ends use the part of the window that exists."""
    if window <= 1 or len(values) < 3:
        return list(values)
    half = window // 2
    out = []
    for i in range(len(values)):
        part = values[max(0, i - half) : i + half + 1]
        out.append(sum(part) / len(part))
    return out


def limit_rate(values: Sequence[float], max_step: float) -> list[float]:
    """Clamp the change between consecutive samples (e.g. degrees per key) to remove whip pans."""
    out = list(values[:1])
    for v in values[1:]:
        step = max(-max_step, min(max_step, v - out[-1]))
        out.append(out[-1] + step)
    return out


def smooth_keys(keys: Sequence[Key], window: int, max_degrees_per_key: float) -> list[Key]:
    """Smooth positions and angles of a key sequence, and limit how fast the camera turns."""
    if len(keys) < 3:
        return list(keys)
    cols = {name: [getattr(k.pose, name) for k in keys] for name in ("x", "y", "z", "fov")}
    pitch = limit_rate(smooth([k.pose.pitch for k in keys], window), max_degrees_per_key)
    yaw = limit_rate(smooth(unwrap([k.pose.yaw for k in keys]), window), max_degrees_per_key)
    xs, ys, zs = (smooth(cols[c], window) for c in ("x", "y", "z"))
    return [Key(k.tick, Pose(xs[i], ys[i], zs[i], pitch[i], yaw[i], cols["fov"][i])) for i, k in enumerate(keys)]


MIN_KEYS = 4  # cubic interpolation needs 4 keys; HLAE stores keys by time, so their ticks must differ


def padded(keys: Sequence[Key]) -> list[Key]:
    """Keys sorted by tick, unique ticks, at least MIN_KEYS (a static shot repeats its pose)."""
    unique = {k.tick: k for k in keys}
    out = [unique[t] for t in sorted(unique)]
    while len(out) < MIN_KEYS:
        out.append(Key(out[-1].tick + 1, out[-1].pose))
    return out


def campath_xml(keys: Sequence[Key], tick_to_time: Callable[[float], float]) -> str:
    """HLAE campath with cubic position/FOV and spherical-cubic rotation interpolation, held at both ends."""
    if not keys:
        raise ValueError("a camera path needs at least one key")
    keys = padded(keys)
    lines = ['<?xml version="1.0"?>',
             '<campath positionInterp="cubic" rotationInterp="sCubic" fovInterp="cubic" hold="">', "<points>"]
    for k in keys:
        p = k.pose
        attrs = {"t": tick_to_time(k.tick), "x": p.x, "y": p.y, "z": p.z, "fov": p.fov, "rx": 0.0, "ry": p.pitch,
                 "rz": p.yaw}
        lines.append("<p " + " ".join(f"{name}={quoteattr(f'{value:.6f}')}" for name, value in attrs.items()) + "/>")
    lines += ["</points>", "</campath>", ""]
    return "\n".join(lines)


def write_campath(path: Path, keys: Sequence[Key], tick_to_time: Callable[[float], float]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(campath_xml(keys, tick_to_time), encoding="utf-8")
