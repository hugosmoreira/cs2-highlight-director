"""Camera math, campath files, the collision raycaster and recipe placement on synthetic geometry."""

import dataclasses
import math
import re

import numpy as np
import pytest

from cs2hd.camera import Key, Pose, campath_xml, densify, limit_rate, look_at, smooth_keys, unwrap
from cs2hd.geometry import Geometry, blocks_sight
from cs2hd.highlights import detect
from cs2hd.model import CT, Kill, Match, Player, PlayerFrame, Round, T, Timeline
from cs2hd.shots import Failed, Placer, Recipe, RecipeError, Shot, load_recipes


def box(lo, hi):
    """12 triangles of an axis-aligned box (closed, so its inside is sealed)."""
    (x0, y0, z0), (x1, y1, z1) = lo, hi
    v = [(x0, y0, z0), (x1, y0, z0), (x1, y1, z0), (x0, y1, z0), (x0, y0, z1), (x1, y0, z1), (x1, y1, z1), (x0, y1, z1)]
    faces = [(0, 1, 2), (0, 2, 3), (4, 6, 5), (4, 7, 6), (0, 4, 5), (0, 5, 1), (1, 5, 6), (1, 6, 2),
             (2, 6, 7), (2, 7, 3), (3, 7, 4), (3, 4, 0)]
    return [[v[a], v[b], v[c]] for a, b, c in faces]


def room():
    """A 2000 x 2000 x 600 room (floor at 0) with a pillar in the middle and a solid block in a corner."""
    tris = box((-1000, -1000, 0), (1000, 1000, 600))  # walls/floor/ceiling seen from inside
    tris += box((-50, -50, 0), (50, 50, 600))  # pillar at the centre
    tris += box((600, 600, 0), (1000, 1000, 600))  # a solid corner block
    return Geometry(np.array(tris, dtype=np.float32), cell=128)


# ------------------------------------------------------------------ camera


def test_look_at():
    assert look_at((0, 0, 0), (10, 0, 0)) == pytest.approx((0, 0))
    assert look_at((0, 0, 0), (0, 10, 0)) == pytest.approx((0, 90))
    pitch, _ = look_at((0, 0, 100), (100, 0, 0))
    assert pitch == pytest.approx(45)  # positive pitch looks down


def test_unwrap_and_rate_limit():
    assert unwrap([170, -170, -160]) == [170, 190, 200]
    assert limit_rate([0, 30, 30], 10) == [0, 10, 20]


def test_smooth_keys_removes_jitter_and_whip_pans():
    keys = [Key(t, Pose(t, 0, 0, 0, 90 * (t % 2), 90)) for t in range(10)]  # yaw flips 0/90 every key
    smoothed = smooth_keys(keys, window=5, max_degrees_per_key=5)
    yaws = [k.pose.yaw for k in smoothed]
    assert max(abs(b - a) for a, b in zip(yaws, yaws[1:])) <= 5 + 1e-9


def test_densify_passes_through_the_keys_and_stays_between_them():
    keys = [Key(t, Pose(x, 0, 0, 0, yaw, 90)) for t, x, yaw in ((0, 0, 170), (16, 100, -170), (32, 100, -170),
                                                                (48, 300, 160))]
    dense = densify(keys, step=2)
    assert len(dense) == 3 * 8 + 1 and [k.tick for k in dense[::8]] == [0, 16, 32, 48]
    assert [round(k.pose.x) for k in dense[::8]] == [0, 100, 100, 300]
    assert all(b.tick > a.tick for a, b in zip(dense, dense[1:]))
    assert max(abs(b.pose.yaw - a.pose.yaw) for a, b in zip(dense, dense[1:])) < 10  # no 340 degree spin at +-180
    assert 'positionInterp="linear"' in campath_xml(dense, lambda t: t / 64, linear=True)


def test_campath_xml_pads_static_shots_and_maps_time():
    xml = campath_xml([Key(100, Pose(1, 2, 3, 10, 20, 70))], lambda tick: tick / 64 + 43)
    times = [float(t) for t in re.findall(r'<p t="([0-9.]+)"', xml)]
    assert len(times) == 4 and len(set(times)) == 4  # >= 4 keys at distinct times (HLAE needs them)
    assert times[0] == pytest.approx(100 / 64 + 43)
    assert 'hold=""' in xml and 'ry="10.000000"' in xml and 'rz="20.000000"' in xml and 'rx="0.000000"' in xml


# ------------------------------------------------------------------ geometry


def test_blocks_sight_filter():
    assert blocks_sight("physics_group_concrete") and blocks_sight("physics_sky")
    for name in ("physics_npcclip_playerclip", "physics_csgo_grenadeclip", "physics_passbullets_chainlink",
                 "physics_group_glass", "physics_group_chainlink"):
        assert not blocks_sight(name)


def test_raycaster():
    geo = room()
    assert geo.visible((-500, -500, 100), (-500, 500, 100))
    assert not geo.visible((-500, 0, 100), (500, 0, 100))  # the pillar
    hit = geo.first_hit((-500, 0, 100), (500, 0, 100))
    assert hit == pytest.approx(450 / 1000)
    assert geo.distance((0, -500, 100), (0, 0, 1), 1000) == pytest.approx(500)  # ceiling 500 above
    assert not geo.visible((800, 800, 100), (-500, -500, 100))  # inside the solid block: sealed
    assert geo.clearance((-500, -500, 100), 50) and not geo.clearance((-990, 0, 100), 20)


# ------------------------------------------------------------------ recipes


def test_builtin_recipes_load_and_validate(tmp_path):
    recipes = load_recipes()
    assert set(recipes) >= {"victim_closeup", "reverse", "overhead", "wide", "orbit"}
    assert recipes["orbit"].slow_motion > 1 and recipes["victim_closeup"].fallback == "reverse"
    (tmp_path / "mine.toml").write_text('name = "victim_closeup"\nshot = "static"\nper_kill = true\n'
                                        'anchor = "victim"\naim = "victim"\nfov = 50\n')
    assert load_recipes(tmp_path)["victim_closeup"].fov == 50  # user recipes override built-ins
    with pytest.raises(RecipeError, match="spin"):
        Recipe.from_dict({"name": "x", "shot": "static", "per_kill": True, "anchor": "victim", "aim": "victim",
                          "spin": 1}, "x.toml")
    with pytest.raises(RecipeError, match="shot"):
        Recipe.from_dict({"name": "x", "shot": "drone", "per_kill": True, "anchor": "victim", "aim": "victim"}, "x")
    (tmp_path / "bad.toml").write_text('name = "bad"\nshot = "static"\nper_kill = true\nanchor = "victim"\n'
                                       'aim = "victim"\nfallback = "wide"\n')
    with pytest.raises(RecipeError, match="per_kill"):  # a per-kill clip cannot fall back to a whole-highlight one
        load_recipes(tmp_path)


def _scene():
    """t1 at (-600, -600) kills c1 at (-600, 400), both in the open part of the room."""
    killer, victim = (-600.0, -600.0, 0.0), (-600.0, 400.0, 0.0)
    kill = Kill(tick=1000, round=1, victim="c1", victim_name="c1", victim_team=CT, attacker="t1", attacker_name="t1",
                attacker_team=T, weapon="ak47", attacker_pos=killer, victim_pos=victim)
    rnd = Round(1, 0, 0, 5000, T, "bomb_exploded", {"t1": T, "c1": CT})
    match = Match("x.dem", "de_test", 64, "", {"t1": Player("t1", "t1"), "c1": Player("c1", "c1")}, [rnd], [kill])
    h = detect(match)[0]
    frames = {t: {"t1": PlayerFrame("t1", "t1", T, *killer, 90, True),
                  "c1": PlayerFrame("c1", "c1", CT, *victim, -90, t < 1000)} for t in range(h.start_tick, h.end_tick + 1)}
    return h, Timeline(h.start_tick, h.end_tick, frames, [], [])


def test_static_placement_stays_clear_and_sees_the_victim():
    geo = room()
    h, timeline = _scene()
    shot = Placer(h, timeline, geo, load_recipes()).shots("victim_closeup")[0]
    assert isinstance(shot, Shot) and shot.recipe == "victim_closeup"
    cam = np.array(shot.keys[0].pose.pos)
    assert geo.clearance(cam, 14) and geo.visible(cam, (-600, 400, 40))
    assert 80 <= math.dist(cam[:2], (-600, 400)) <= 160


def test_track_and_orbit():
    geo = room()
    h, timeline = _scene()
    placer = Placer(h, timeline, geo, load_recipes())
    overhead = placer.shots("overhead")[0]
    assert isinstance(overhead, Shot) and len(overhead.keys) > 4
    assert all(k.pose.z < 600 for k in overhead.keys)  # stays under the ceiling
    # The final (smoothed) path is clear of geometry and keeps the player in sight.
    assert all(geo.clearance(k.pose.pos, 14) and geo.visible(k.pose.pos, (-600, -600, 40)) for k in overhead.keys)
    orbit = placer.shots("orbit")[0]
    assert isinstance(orbit, Shot) and orbit.slow_motion == 4 and not orbit.aligned
    assert orbit.start_tick < 1000 < orbit.end_tick


def test_fallback_and_failure_are_explained():
    geo = room()
    h, timeline = _scene()
    base = load_recipes()
    impossible = Recipe("closeup_in_wall", "static", True, "victim", "victim", distance=(5000, 6000),
                        height=(0, 1), bearing=(0, 10), need_visible=("victim",), fallback="reverse")
    shot = Placer(h, timeline, geo, {**base, "closeup_in_wall": impossible}).shots("closeup_in_wall")[0]
    assert isinstance(shot, Shot) and shot.recipe == "reverse"
    assert (shot.angle, shot.instead_of) == ("reverse_k1", "closeup_in_wall_k1")  # named after what it is
    assert "closeup_in_wall" in shot.info["fallback_because"][0]
    dead_end = Recipe("nowhere", "static", True, "victim", "victim", distance=(5000, 6000), height=(0, 1),
                      bearing=(0, 10), need_visible=("victim",))
    failed = Placer(h, timeline, geo, {**base, "nowhere": dead_end}).shots("nowhere")[0]
    assert isinstance(failed, Failed) and "no usable spot" in failed.reasons[0]


def test_per_kill_shots_are_numbered_over_all_kills():
    geo = room()
    h, timeline = _scene()
    blind = Kill(tick=h.start_tick + 10, round=1, victim="c2", victim_name="c2", victim_team=CT, attacker="t1",
                 attacker_name="t1", attacker_team=T, weapon="ak47")  # no positions in the demo
    h = dataclasses.replace(h, kills=[dataclasses.replace(h.kills[0], kill=blind), *h.kills])
    first, second = Placer(h, timeline, geo, load_recipes()).shots("victim_closeup")
    assert isinstance(first, Failed) and first.angle == "victim_closeup_k1" and "no positions" in first.reasons[0]
    assert isinstance(second, Shot) and second.angle == "victim_closeup_k2" and second.kill_index == 2
