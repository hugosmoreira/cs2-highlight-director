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
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

import numpy as np

from .camera import Key, Pose, angle_diff, densify, look_at, pose_looking_at, smooth, smooth_keys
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
TRACK_MAX_SPEED = 1000.0  # units/s; a following camera that would have to move faster cuts instead
TRACK_SECONDS_PER_CUT = 10.0  # more cuts than one per this many seconds: the shot is not usable
CUT_TICKS = 0.05  # a cut happens within this many ticks, far less than one video frame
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
        if not recipe.fallback:
            continue
        if recipe.fallback not in recipes:
            raise RecipeError(f"recipe {recipe.name}: fallback {recipe.fallback!r} does not exist")
        if recipes[recipe.fallback].per_kill != recipe.per_kill:
            raise RecipeError(f"recipe {recipe.name}: fallback {recipe.fallback!r} must also have "
                              f"per_kill = {str(recipe.per_kill).lower()} (one clip per kill cannot be replaced by "
                              "one clip per highlight, or the other way round)")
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
    instead_of: str | None = None  # the angle that was asked for, when this is its fallback
    linear: bool = False  # keys are dense: play them back with linear interpolation
    kill_index: int | None = None  # per-kill shots: N of _k<N>, counted over all the highlight's kills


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
        if not recipe.per_kill:
            return [self._with_fallback(recipe, None, 0)]
        out: list[Shot | Failed] = []
        # Numbered like the victim POVs: over all kills, also the ones the demo has no positions for.
        for i, hk in enumerate(self.h.kills, start=1):
            if hk.kill not in self.kills:
                out.append(Failed(f"{recipe.name}_k{i}", ["the demo has no positions for this kill"]))
                continue
            shot = self._with_fallback(recipe, hk.kill, i)
            if isinstance(shot, Shot):
                shot.kill_index = i
            out.append(shot)
        return out

    def _with_fallback(self, recipe: Recipe, kill: Kill | None, index: int) -> Shot | Failed:
        """A fallback shot is named after the recipe that made it (instead_of says what it replaces)."""
        def angle_of(r: Recipe) -> str:
            return f"{r.name}_k{index}" if r.per_kill else r.name

        requested = angle_of(recipe)
        reasons, tried = [], set()
        while recipe is not None and recipe.name not in tried:
            tried.add(recipe.name)
            result = self._place(recipe, angle_of(recipe), kill)
            if isinstance(result, Shot):
                if reasons:
                    result.instead_of = requested
                    result.info["fallback_because"] = reasons
                return result
            reasons.append(f"{recipe.name}: {result}")
            recipe = self.recipes.get(recipe.fallback) if recipe.fallback else None
        return Failed(requested, reasons)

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
        i = int(np.clip(np.searchsorted(self.ticks, tick), 0, len(self.ticks) - 1))
        if i > 0 and abs(self.ticks[i - 1] - tick) < abs(self.ticks[i] - tick):
            i -= 1  # the nearest tick we have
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
        toward = np.mean([_vec(k.victim_pos) for k in self.kills], axis=0) - path[0] if self.kills else (1.0, 0, 0)
        behind = -_unit_xy(_vec(toward))
        bearing = math.degrees(math.atan2(behind[1], behind[0]))  # the camera starts behind the player
        h1 = recipe.height[1]
        allowed = []
        for target in targets:
            up = self.geo.distance(target + (0, 0, EYE - CHEST), (0, 0, 1), h1 + 64)
            allowed.append(h1 if up is None else max(0.0, min(h1, up - 24)))
        heights = [min(a, s) for a, s in zip(allowed, smooth(allowed, recipe.smooth_keys))]

        # 1. A checked camera position per key (lower and/or swung around the player where needed).
        raw: list[np.ndarray | None] = []
        lowered = 0
        previous = None
        for target, feet, height in zip(targets, path, heights):
            found = self._track_camera(recipe, target, feet, height, bearing, previous)
            if found is None:
                raw.append(None)
                continue
            previous, bearing, used_height = found
            lowered += used_height < recipe.min_height
            raw.append(previous)
        placed = [c for c in raw if c is not None]
        if len(placed) / len(raw) < recipe.min_visible_fraction:
            return f"a clear camera spot above the player exists for only {len(placed) / len(raw):.0%} of the path"
        filled, last_cam = [], placed[0]
        for cam in raw:  # where no spot exists the camera holds its last position
            last_cam = cam if cam is not None else last_cam
            filled.append(last_cam)

        # 2. Smooth the path, then check it again: smoothing can pull the camera into a wall.
        cols = [smooth([c[i] for c in filled], recipe.smooth_keys) for i in range(3)]
        final, good, repaired = [], 0, 0
        for i, (cam_raw, feet) in enumerate(zip(filled, path)):
            cam_smooth = np.array([cols[0][i], cols[1][i], cols[2][i]])
            choice = usable = None
            for blend in (0.0, 0.5, 1.0):  # move back toward the checked position until it is fine
                cam = cam_smooth + (cam_raw - cam_smooth) * blend
                if self._sees_player(cam, feet) and self.geo.clearance(cam, CLEARANCE):
                    usable = usable or (cam, blend)
                    if not final or self.geo.visible(final[-1], cam):
                        choice = (cam, blend)
                        break
            if choice is None and final and self._sees_player(final[-1], feet):
                choice = (final[-1], 1.0)  # stay put rather than fly through a wall; the aim keeps following
            choice = choice or usable  # a spot behind a wall: reached with a cut (below)
            good += choice is not None
            cam, blend = choice or (cam_raw, 1.0)
            repaired += choice is not None and blend > 0
            final.append(cam)
        fraction = good / len(final)
        if fraction < recipe.min_visible_fraction:
            return f"the camera path is clear and sees the player for only {fraction:.0%} of its length"

        # 3. Where the next position is behind a wall or too far to fly to, cut instead of flying through.
        max_step = TRACK_MAX_SPEED * recipe.key_every_ticks / self.tr
        cuts = [i for i in range(1, len(final)) if float(np.linalg.norm(final[i] - final[i - 1])) > max_step
                or not self.geo.visible(final[i - 1], final[i])]
        seconds = (ticks[-1] - ticks[0]) / self.tr
        if len(cuts) > 1 + seconds / TRACK_SECONDS_PER_CUT:
            return f"the camera would have to cut {len(cuts)} times in {seconds:.0f} s to keep the player in view"
        poses = [pose_looking_at(cam, target, recipe.fov) for cam, target in zip(final, targets)]
        keys: list[Key] = []
        for start, end in zip([0, *cuts], [*cuts, len(final)]):
            part = smooth_keys([Key(ticks[i], poses[i]) for i in range(start, end)], recipe.smooth_keys,
                               recipe.max_turn_per_key, positions=False)
            if keys:  # the cut: the old view is held until just before this stretch begins
                keys.append(Key(part[0].tick - CUT_TICKS, keys[-1].pose))
            keys += self._checked_curve(part)  # each stretch is its own curve, so nothing bleeds across a cut
        zs_cam = [c[2] - t[2] for c, t in zip(final, targets)]
        info = {"keys": len(final), "clear_fraction": round(fraction, 2), "lowered_keys": lowered,
                "repaired_keys": repaired, "cuts": len(cuts), "max_height": round(max(zs_cam)),
                "min_height": round(min(zs_cam))}
        return Shot(angle, recipe.name, keys, self.h.start_tick, self.h.end_tick, info=info, linear=True)

    def _checked_curve(self, part: list[Key]) -> list[Key]:
        """The smooth curve through checked keys; where it bulges too close to a wall between two keys, that
        piece goes straight instead (the straight line between them is known to be clear)."""
        dense = densify(part)
        if len(part) < 3:
            return dense
        out, i = [], 0
        for a, b in zip(part, part[1:]):
            piece = []
            while i < len(dense) and dense[i].tick < b.tick:
                piece.append(dense[i])
                i += 1
            if any(not self.geo.clearance(k.pose.pos, CLEARANCE) for k in piece[1:]):
                pa, pb = _vec(a.pose.pos), _vec(b.pose.pos)
                straight = [pa + (pb - pa) * (k.tick - a.tick) / (b.tick - a.tick) for k in piece]
                piece = [Key(k.tick, replace(k.pose, x=float(p[0]), y=float(p[1]), z=float(p[2])))
                         for k, p in zip(piece, straight)]
            out += piece
        return [*out, dense[-1]]

    def _sees_player(self, cam: np.ndarray, feet: np.ndarray) -> bool:
        return self.geo.visible(cam, feet + (0, 0, CHEST)) or self.geo.visible(cam, feet + (0, 0, HEAD))

    def _track_camera(self, recipe: Recipe, target: np.ndarray, feet: np.ndarray, max_height: float, bearing: float,
                      previous: np.ndarray | None) -> tuple[np.ndarray, float, float] | None:
        """A clear spot above/behind the player: full height first, then lower; the current side first, then
        swung around the player; spots the camera can reach from its previous position without crossing a
        wall first. Returns (position, bearing, height) or None."""
        for reachable in ((True, False) if previous is not None else (False,)):
            for scale in (1.0, 0.7, 0.45):
                height = max_height * scale
                if height < 30:
                    break
                pitch = recipe.pitch if height >= recipe.min_height else recipe.low_pitch
                back = height / math.tan(math.radians(pitch))
                for offset in (0, 30, -30, 60, -60, 90, -90, 135, -135, 180):
                    a = math.radians(bearing + offset)
                    cam = target + (math.cos(a) * back, math.sin(a) * back, EYE - CHEST + height)
                    if reachable and not self.geo.visible(previous, cam):
                        continue
                    if self._sees_player(cam, feet) and self.geo.clearance(cam, CLEARANCE):
                        return cam, bearing + offset, height
        return None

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
