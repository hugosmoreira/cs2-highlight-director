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


def smooth_keys(keys: Sequence[Key], window: int, max_degrees_per_key: float, positions: bool = True) -> list[Key]:
    """Smooth the angles (and, unless positions=False, the positions) of a key sequence, and limit how fast
    the camera turns. Positions that were checked against the map must not be moved again afterwards."""
    if len(keys) < 3:
        return list(keys)
    cols = {name: [getattr(k.pose, name) for k in keys] for name in ("x", "y", "z", "fov")}
    pitch = limit_rate(smooth([k.pose.pitch for k in keys], window), max_degrees_per_key)
    yaw = limit_rate(smooth(unwrap([k.pose.yaw for k in keys]), window), max_degrees_per_key)
    xs, ys, zs = (smooth(cols[c], window) if positions else cols[c] for c in ("x", "y", "z"))
    return [Key(k.tick, Pose(xs[i], ys[i], zs[i], pitch[i], yaw[i], cols["fov"][i])) for i, k in enumerate(keys)]


def densify(keys: Sequence[Key], step: float = 2.0) -> list[Key]:
    """A smooth curve through the keys (cubic Hermite), sampled every `step` ticks.

    Played back with linear interpolation this looks the same as a spline, but nothing outside these keys
    can influence it: HLAE's own cubic interpolation overshoots for several frames around a camera cut.
    """
    if len(keys) < 3:
        return list(keys)
    t = [float(k.tick) for k in keys]
    cols = [[getattr(k.pose, name) for k in keys] for name in ("x", "y", "z", "pitch", "fov")]
    cols.append(unwrap([k.pose.yaw for k in keys]))
    last = len(keys) - 1
    slopes = [[(c[min(i + 1, last)] - c[max(i - 1, 0)]) / (t[min(i + 1, last)] - t[max(i - 1, 0)])
               for i in range(len(keys))] for c in cols]
    out = []
    for i in range(last):
        dt = t[i + 1] - t[i]
        steps = max(1, round(dt / step))
        for j in range(steps):
            s = j / steps
            h00, h10 = 2 * s**3 - 3 * s**2 + 1, s**3 - 2 * s**2 + s
            h01, h11 = -2 * s**3 + 3 * s**2, s**3 - s**2
            x, y, z, pitch, fov, yaw = (h00 * c[i] + h10 * dt * m[i] + h01 * c[i + 1] + h11 * dt * m[i + 1]
                                        for c, m in zip(cols, slopes))
            out.append(Key(t[i] + s * dt, Pose(x, y, z, pitch, yaw, fov)))
    out.append(keys[-1])
    return out


MIN_KEYS = 4  # cubic interpolation needs 4 keys; HLAE stores keys by time, so their ticks must differ


def padded(keys: Sequence[Key]) -> list[Key]:
    """Keys sorted by tick, unique ticks, at least MIN_KEYS (a static shot repeats its pose)."""
    unique = {k.tick: k for k in keys}
    out = [unique[t] for t in sorted(unique)]
    while len(out) < MIN_KEYS:
        out.append(Key(out[-1].tick + 1, out[-1].pose))
    return out


def campath_xml(keys: Sequence[Key], tick_to_time: Callable[[float], float], linear: bool = False) -> str:
    """HLAE campath, held at both ends. Cubic interpolation by default; linear for paths that are already
    dense (densify) or contain cuts."""
    if not keys:
        raise ValueError("a camera path needs at least one key")
    keys = padded(keys)
    interp = ("linear", "sLinear", "linear") if linear else ("cubic", "sCubic", "cubic")
    lines = ['<?xml version="1.0"?>',
             f'<campath positionInterp="{interp[0]}" rotationInterp="{interp[1]}" fovInterp="{interp[2]}" hold="">',
             "<points>"]
    for k in keys:
        p = k.pose
        attrs = {"t": tick_to_time(k.tick), "x": p.x, "y": p.y, "z": p.z, "fov": p.fov, "rx": 0.0, "ry": p.pitch,
                 "rz": p.yaw}
        lines.append("<p " + " ".join(f"{name}={quoteattr(f'{value:.6f}')}" for name, value in attrs.items()) + "/>")
    lines += ["</points>", "</campath>", ""]
    return "\n".join(lines)


def write_campath(path: Path, keys: Sequence[Key], tick_to_time: Callable[[float], float],
                  linear: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(campath_xml(keys, tick_to_time, linear), encoding="utf-8")
