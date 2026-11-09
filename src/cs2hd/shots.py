"""Free-camera shots: data-driven recipes (TOML) placed with the map's collision geometry.

A recipe says where the camera may go (distance, height and bearing around an anchor), what it looks
at, which players must be visible, and which recipe to use instead when no spot works. Placement
samples candidate positions, rejects those inside or touching walls, under a too-low ceiling, outside
the map, or without a clear view of the required players, scores the rest and keeps the best. Every
decision is recorded so highlight.json can say why a shot looks the way it does.

Built-in recipes live in src/cs2hd/recipes; a recipes_dir in config.toml adds or overrides them by name.
"""

from __future__ import annotations

import math
import tomllib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field, fields
from pathlib import Path

import numpy as np

from .camera import Key, Pose, angle_diff, look_at, pose_looking_at, smooth, smooth_keys
from .geometry import Geometry
from .highlights import Highlight
from .model import Kill, Timeline

BUILTIN_DIR = Path(__file__).parent / "recipes"
SHOT_KINDS = ("static", "track", "orbit")
ANCHORS = ("victim", "killer", "action")
EYE = 62.0  # standing eye height (CS2 is ~64; a little lower also suits crouching players)
CHEST = 40.0
HEAD = 60.0
CLEARANCE = 14.0  # a camera this close to geometry would clip into it
SUBJECTS = ("victim", "killer", "victims")


class RecipeError(Exception):
    pass


@dataclass(frozen=True)
class Recipe:
    name: str
    shot: str
    per_kill: bool
    anchor: str
    aim: str
    fov: float = 70.0
    distance: tuple[float, float] = (100.0, 200.0)
    height: tuple[float, float] = (0.0, 50.0)
    bearing: tuple[float, float] = (0.0, 360.0)
    both_sides: bool = False
    aim_toward_killer: float = 0.0
    need_visible: tuple[str, ...] = ()
    want_visible: tuple[str, ...] = ()
    fallback: str = ""
    min_visible_fraction: float = 0.6
    # track
    pitch: float = 78.0
    low_pitch: float = 55.0
    min_height: float = 180.0
    key_every_ticks: int = 16
    smooth_keys: int = 9
    max_turn_per_key: float = 6.0
    # orbit
    sweep: float = 140.0
    window_seconds: tuple[float, float] = (-1.0, 0.75)
    slow_motion: int = 1

    @classmethod
    def from_dict(cls, data: dict, source: str) -> Recipe:
        names = {f.name for f in fields(cls)}
        unknown = sorted(set(data) - names)
        if unknown:
            raise RecipeError(f"{source}: unknown keys {', '.join(unknown)}")
        data = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items()}
        try:
            recipe = cls(**data)
        except TypeError as e:
            raise RecipeError(f"{source}: {e}") from None
        if recipe.shot not in SHOT_KINDS:
            raise RecipeError(f"{source}: shot must be one of {', '.join(SHOT_KINDS)}")
        for key in ("anchor", "aim"):
            if getattr(recipe, key) not in ANCHORS:
                raise RecipeError(f"{source}: {key} must be one of {', '.join(ANCHORS)}")
        bad = sorted(set(recipe.need_visible + recipe.want_visible) - set(SUBJECTS))
        if bad:
            raise RecipeError(f"{source}: unknown subjects {', '.join(bad)} (use {', '.join(SUBJECTS)})")
        if recipe.shot == "orbit" and not recipe.per_kill:
            raise RecipeError(f"{source}: an orbit shot circles one victim, so per_kill must be true")
        if recipe.slow_motion < 1:
            raise RecipeError(f"{source}: slow_motion must be 1 or more")
        return recipe


def load_recipes(extra_dir: Path | None = None) -> dict[str, Recipe]:
    """Built-in recipes, then the user's (same name = override)."""
    recipes = {}
    for folder in (BUILTIN_DIR, extra_dir):
        if folder is None or not folder.is_dir():
            continue
        for path in sorted(folder.glob("*.toml")):
            try:
                data = tomllib.loads(path.read_text(encoding="utf-8"))
            except tomllib.TOMLDecodeError as e:
                raise RecipeError(f"{path}: {e}") from None
            recipe = Recipe.from_dict(data, str(path))
            recipes[recipe.name] = recipe
    for recipe in recipes.values():
        if recipe.fallback and recipe.fallback not in recipes:
            raise RecipeError(f"recipe {recipe.name}: fallback {recipe.fallback!r} does not exist")
    return recipes


# ---------------------------------------------------------------------- placement


@dataclass
class Shot:
    angle: str  # file name part, e.g. victim_closeup_k1
    recipe: str  # the recipe that produced it (differs from the angle's after a fallback)
    keys: list[Key]
    start_tick: int
    end_tick: int
    slow_motion: int = 1
    aligned: bool = True
    info: dict = field(default_factory=dict)


@dataclass
class Failed:
    angle: str
    reasons: list[str]


def _vec(p) -> np.ndarray:
    return np.asarray(p, dtype=np.float64)


def _rotate(direction: np.ndarray, degrees: float) -> np.ndarray:
    a = math.radians(degrees)
    c, s = math.cos(a), math.sin(a)
    return np.array([direction[0] * c - direction[1] * s, direction[0] * s + direction[1] * c, 0.0])


def _unit_xy(v: np.ndarray) -> np.ndarray:
    v = np.array([v[0], v[1], 0.0])
    n = np.linalg.norm(v)
    return v / n if n > 1e-6 else np.array([1.0, 0.0, 0.0])


def _in_frame(pose: Pose, point, aspect: float = 16 / 9) -> bool:
    """Whether a point is inside the camera's view (a slightly shrunk frame)."""
    pitch, yaw = look_at(pose.pos, point)
    half_h = math.radians(pose.fov) / 2 * 0.85
    half_v = math.atan(math.tan(math.radians(pose.fov) / 2) / aspect) * 0.85
    return abs(math.radians(angle_diff(pose.yaw, yaw))) <= half_h and abs(math.radians(pitch - pose.pitch)) <= half_v


class Placer:
    """Places the free cameras of one highlight."""

    def __init__(self, highlight: Highlight, timeline: Timeline, geometry: Geometry, recipes: dict[str, Recipe],
                 tickrate: int = 64):
        self.h, self.timeline, self.geo, self.recipes, self.tr = highlight, timeline, geometry, recipes, tickrate
        self.ticks = sorted(timeline.players)
        self.kills = [hk.kill for hk in highlight.kills if hk.kill.attacker_pos and hk.kill.victim_pos]

    # ------------------------------------------------------------------ public

    def shots(self, recipe_name: str) -> list[Shot | Failed]:
        recipe = self.recipes[recipe_name]
        if recipe.per_kill:
            return [self._with_fallback(recipe, f"{recipe.name}_k{i}", kill)
                    for i, kill in enumerate(self.kills, start=1)]
        return [self._with_fallback(recipe, recipe.name, None)]

    def _with_fallback(self, recipe: Recipe, angle: str, kill: Kill | None) -> Shot | Failed:
        reasons, tried = [], set()
        while recipe is not None and recipe.name not in tried:
            tried.add(recipe.name)
            result = self._place(recipe, angle, kill)
            if isinstance(result, Shot):
                if reasons:
                    result.info["fallback_because"] = reasons
                return result
            reasons.append(f"{recipe.name}: {result}")
            recipe = self.recipes.get(recipe.fallback) if recipe.fallback else None
        return Failed(angle, reasons)

    def _place(self, recipe: Recipe, angle: str, kill: Kill | None) -> Shot | str:
        if recipe.shot == "static":
            return self._static(recipe, angle, kill)
        if recipe.shot == "track":
            return self._track(recipe, angle)
        if kill is None:
            return "an orbit needs a kill (this fallback cannot replace a whole-highlight shot)"
        return self._orbit(recipe, angle, kill)

    # ------------------------------------------------------------------ positions

    def player_at(self, steamid: str, tick: float) -> np.ndarray | None:
        if not self.ticks:
            return None
        i = min(range(len(self.ticks)), key=lambda j: abs(self.ticks[j] - tick)) if len(self.ticks) < 64 else \
            int(np.clip(np.searchsorted(self.ticks, tick), 0, len(self.ticks) - 1))
        frame = self.timeline.players[self.ticks[i]].get(steamid)
        return _vec((frame.x, frame.y, frame.z)) if frame else None

    def _subject_points(self, name: str, kill: Kill | None) -> list[list[np.ndarray]]:
        """For each moment that matters, the points of the subject (any one visible counts)."""
        kills = [kill] if kill is not None else self.kills
        moments = []
        for k in kills:
            killer, victim = _vec(k.attacker_pos), _vec(k.victim_pos)
            if name == "killer":
                moments.append([killer + (0, 0, EYE), killer + (0, 0, CHEST)])
            elif name in ("victim", "victims"):
                moments.append([victim + (0, 0, CHEST), victim + (0, 0, HEAD)])
                before = self.player_at(k.victim, k.tick - self.tr // 2)
                if name == "victim" and before is not None:
                    moments.append([before + (0, 0, CHEST), before + (0, 0, HEAD)])
        return moments

    def _anchor(self, recipe: Recipe, kill: Kill | None, which: str) -> tuple[np.ndarray, np.ndarray]:
        """(point at eye level, reference direction in the ground plane) for anchor/aim `which`."""
        if kill is not None and which in ("victim", "killer"):
            victim, killer = _vec(kill.victim_pos), _vec(kill.attacker_pos)
            if which == "victim":
                return victim + (0, 0, EYE), _unit_xy(killer - victim)
            return killer + (0, 0, EYE), _unit_xy(victim - killer)
        points = [_vec(k.attacker_pos) for k in self.kills] + [_vec(k.victim_pos) for k in self.kills]
        own = self.player_at(self.h.player, self.h.start_tick)
        if own is not None:
            points.append(own)
        centre = np.mean(points, axis=0)
        first = self.kills[0] if self.kills else None
        ref = _unit_xy(_vec(first.victim_pos) - _vec(first.attacker_pos)) if first else np.array([1.0, 0, 0])
        return centre + (0, 0, EYE), ref

    def _visible_any(self, cam: np.ndarray, points: list[np.ndarray]) -> bool:
        return any(self.geo.visible(cam, p) for p in points)

    def _usable(self, cam: np.ndarray, rejected: Counter) -> bool:
        lo, hi = self.geo.bounds
        if np.any(cam < lo) or np.any(cam > hi):
            rejected["outside the map"] += 1
            return False
        if self.geo.distance(cam, (0, 0, -1), 4000) is None:
            rejected["no floor below (outside the map)"] += 1
            return False
        if not self.geo.clearance(cam, CLEARANCE):
            rejected["inside or touching a wall"] += 1
            return False
        return True

    # ------------------------------------------------------------------ shots

    def _static(self, recipe: Recipe, angle: str, kill: Kill | None) -> Shot | str:
        anchor, ref = self._anchor(recipe, kill, recipe.anchor)
        if recipe.aim == recipe.anchor:
            base_aim = anchor - (0, 0, EYE - CHEST)
        else:
            base_aim = self._anchor(recipe, kill, recipe.aim)[0]
        toward = _unit_xy(_vec(kill.attacker_pos) - base_aim) if (recipe.aim_toward_killer and kill) else None

        def aim_for(distance: float) -> np.ndarray:
            # Shift toward the killer by a share of the camera's own distance, so the subject stays in frame
            # however far away the killer is.
            return base_aim if toward is None else base_aim + toward * recipe.aim_toward_killer * distance
        b0, b1 = recipe.bearing
        bearings = list(np.arange(b0, b1 + 1e-6, 15.0)) if b1 - b0 < 360 else list(np.arange(0.0, 360.0, 15.0))
        if recipe.both_sides:
            bearings += [-b for b in bearings if -b % 360 not in {b % 360 for b in bearings}]
        need = {s: self._subject_points(s, kill) for s in recipe.need_visible}
        want = {s: self._subject_points(s, kill) for s in recipe.want_visible}
        mid_d, mid_h, mid_b = (sum(recipe.distance) / 2, sum(recipe.height) / 2, (b0 + b1) / 2)
        rejected: Counter = Counter()
        best: tuple[float, Pose, dict] | None = None
        candidates = 0
        for d in np.linspace(*recipe.distance, 4):
            for hgt in np.linspace(*recipe.height, 3):
                for b in bearings:
                    candidates += 1
                    cam = anchor + _rotate(ref, b) * d + (0, 0, hgt)
                    pose = pose_looking_at(cam, aim_for(d), recipe.fov)
                    ok = True
                    for subject, moments in need.items():
                        framed = [m for m in moments if _in_frame(pose, m[0])]
                        seen = sum(self._visible_any(cam, m) for m in framed)
                        required = max(1, math.ceil(recipe.min_visible_fraction * len(moments))) if kill is None \
                            else len(moments)
                        if len(framed) < required:
                            rejected[f"the {subject} would be out of frame"] += 1
                            ok = False
                            break
                        if seen < required:
                            rejected[f"no clear view of the {subject}"] += 1
                            ok = False
                            break
                    if not ok or not self._usable(cam, rejected):
                        continue
                    score = 0.0
                    for moments in want.values():
                        score += 2.0 * sum(self._visible_any(cam, m) for m in moments) / max(1, len(moments))
                    framed = [p[0] for m in list(need.values()) + list(want.values()) for p in m]
                    score += 1.5 * sum(_in_frame(pose, p) for p in framed) / max(1, len(framed))
                    span_d = max(1e-6, (recipe.distance[1] - recipe.distance[0]) / 2)
                    span_h = max(1e-6, (recipe.height[1] - recipe.height[0]) / 2)
                    span_b = max(1e-6, (b1 - b0) / 2) if b1 - b0 < 360 else None
                    score -= 0.5 * abs(d - mid_d) / span_d + 0.3 * abs(hgt - mid_h) / span_h
                    if span_b:
                        score -= 0.5 * abs(abs(angle_diff(0, b)) - abs(mid_b)) / span_b
                    if best is None or score > best[0]:
                        best = (score, pose, {"distance": round(float(d)), "height": round(float(hgt)),
                                              "bearing": round(float(b))})
        info = {"candidates": candidates, "rejected": dict(rejected)}
        if best is None:
            top = ", ".join(f"{n} {why}" for why, n in rejected.most_common(3))
            return f"no usable spot among {candidates} candidates ({top})"
        score, pose, chosen = best
        info.update(chosen=chosen, score=round(score, 2))
        return Shot(angle, recipe.name, [Key(self.h.start_tick, pose)], self.h.start_tick, self.h.end_tick, info=info)

    def _track(self, recipe: Recipe, angle: str) -> Shot | str:
        ticks = list(range(self.h.start_tick, self.h.end_tick + 1, recipe.key_every_ticks))
        if ticks[-1] != self.h.end_tick:
            ticks.append(self.h.end_tick)
        path, last = [], None
        for t in ticks:
            p = self.player_at(self.h.player, t)
            last = p if p is not None else last
            if last is None:
                return "no position for the player"
            path.append(last)
        xs = smooth([p[0] for p in path], recipe.smooth_keys)
        ys = smooth([p[1] for p in path], recipe.smooth_keys)
        zs = smooth([p[2] for p in path], recipe.smooth_keys)
        targets = [np.array([x, y, z + CHEST]) for x, y, z in zip(xs, ys, zs)]
        first = self.kills[0] if self.kills else None
        forward = _unit_xy(np.mean([_vec(k.victim_pos) for k in self.kills], axis=0) - path[0]) if first else \
            np.array([1.0, 0, 0])
        h0, h1 = recipe.height
        allowed = []
        for target in targets:
            up = self.geo.distance(target + (0, 0, EYE - CHEST), (0, 0, 1), h1 + 64)
            allowed.append(h1 if up is None else max(0.0, min(h1, up - 24)))
        heights = [min(a, s) for a, s in zip(allowed, smooth(allowed, recipe.smooth_keys))]
        keys, seen, lowered = [], 0, 0
        for t, target, height in zip(ticks, targets, heights):
            pitch = recipe.pitch if height >= recipe.min_height else recipe.low_pitch
            lowered += height < recipe.min_height
            back = height / math.tan(math.radians(pitch))
            cam = target + (0, 0, EYE - CHEST + height) - forward * back
            if height > 24 and self.geo.clearance(cam, CLEARANCE) and self.geo.visible(cam, target):
                seen += 1
            keys.append(Key(t, pose_looking_at(cam, target, recipe.fov)))
        fraction = seen / len(keys)
        if fraction < recipe.min_visible_fraction:
            return f"the player is visible from above in only {fraction:.0%} of the path"
        keys = smooth_keys(keys, recipe.smooth_keys, recipe.max_turn_per_key)
        info = {"keys": len(keys), "visible_fraction": round(fraction, 2), "lowered_keys": lowered,
                "max_height": round(max(heights)), "min_height": round(min(heights))}
        return Shot(angle, recipe.name, keys, self.h.start_tick, self.h.end_tick, info=info)

    def _orbit(self, recipe: Recipe, angle: str, kill: Kill) -> Shot | str:
        w0, w1 = recipe.window_seconds
        start = max(self.h.start_tick, kill.tick + round(w0 * self.tr))
        end = min(self.h.end_tick, kill.tick + round(w1 * self.tr))
        centre = _vec(kill.victim_pos) + (0, 0, CHEST)
        head = _vec(kill.victim_pos) + (0, 0, HEAD)
        side = _unit_xy(_vec(kill.attacker_pos) - _vec(kill.victim_pos))
        ticks = list(range(start, end + 1, recipe.key_every_ticks))
        rejected: Counter = Counter()
        best = None
        for d, hgt in ((sum(recipe.distance) / 2, sum(recipe.height) / 2), (recipe.distance[0], recipe.height[1]),
                       (recipe.distance[1], recipe.height[0])):
            for start_bearing in np.arange(0.0, 360.0, 15.0):
                for direction in (1, -1):
                    keys, ok = [], True
                    for t in ticks:
                        b = start_bearing + direction * recipe.sweep * (t - start) / max(1, end - start)
                        cam = centre + _rotate(side, b) * d + (0, 0, hgt)
                        if not (self.geo.clearance(cam, CLEARANCE) and (self.geo.visible(cam, centre)
                                                                        or self.geo.visible(cam, head))):
                            ok = False
                            break
                        keys.append(Key(t, pose_looking_at(cam, centre, recipe.fov)))
                    if not ok:
                        rejected["view blocked somewhere on the circle"] += 1
                        continue
                    mid = start_bearing + direction * recipe.sweep / 2
                    score = -abs(abs(angle_diff(0, mid)) - 90) / 90  # pass the side-on view mid-sweep
                    if best is None or score > best[0]:
                        best = (score, keys, {"distance": round(d), "height": round(hgt),
                                              "start_bearing": float(start_bearing), "direction": direction})
            if best is not None:
                break
        if best is None:
            return f"no clear {recipe.sweep:.0f} degree circle around the victim ({sum(rejected.values())} tried)"
        score, keys, chosen = best
        return Shot(angle, recipe.name, keys, start, end, slow_motion=recipe.slow_motion, aligned=False,
                    info={"chosen": chosen, "score": round(score, 2), "rejected": dict(rejected)})
