"""VPK/texture decoding, map transforms and the tactical renderer on synthetic data (no CS2 needed)."""

import json
import math
import shutil
import struct
import subprocess

import cairo
import pytest

from cs2hd.highlights import detect
from cs2hd.maps import MapData, Overview, Level, parse_overview, write_png
from cs2hd.model import CT, Kill, Match, Player, PlayerFrame, Round, T, Timeline
from cs2hd.tactical import TEAM_RGB, RenderSettings, TacticalScene, frame_count, frame_tick, lerp_angle, render_still, render_video
from cs2hd.vpk import Vpk
from cs2hd.vtex import VtexError, decode_vtex, lz4_block_decompress

NUKE = '''"de_nuke"
{
	"pos_x"		"-3453"	// upper left world coordinate
	"pos_y"		"2887"
	"scale"		"7"
	"verticalsections"
	{
		"default" { "AltitudeMax" "10000" "AltitudeMin" "-495" }
		"lower" { "AltitudeMax" "-495" "AltitudeMin" "-10000" }
	}
}'''


def build_vpk(files: dict[str, bytes]) -> bytes:
    """A VPK v2 with all data embedded in the _dir file."""
    tree, data = bytearray(), bytearray()
    by_ext: dict[str, dict[str, list[tuple[str, bytes]]]] = {}
    for path, content in files.items():
        folder, _, filename = path.rpartition("/")
        name, _, ext = filename.rpartition(".")
        by_ext.setdefault(ext, {}).setdefault(folder or " ", []).append((name, content))
    for ext, folders in by_ext.items():
        tree += ext.encode() + b"\0"
        for folder, entries in folders.items():
            tree += folder.encode() + b"\0"
            for name, content in entries:
                tree += name.encode() + b"\0" + struct.pack("<IHHIIH", 0, 0, 0x7FFF, len(data), len(content), 0xFFFF)
                data += content
            tree += b"\0"
        tree += b"\0"
    tree += b"\0"
    return struct.pack("<7I", 0x55AA1234, 2, len(tree), len(data), 0, 0, 0) + bytes(tree) + bytes(data)


def lz4_literals(raw: bytes) -> bytes:
    """An LZ4 block holding raw as literals only (valid, just not compressed)."""
    token = min(len(raw), 15) << 4
    out = bytearray([token])
    if len(raw) >= 15:
        rest = len(raw) - 15
        while rest >= 255:
            out.append(255)
            rest -= 255
        out.append(rest)
    return bytes(out) + raw


def build_vtex(width: int, height: int, bgra: bytes, compress: bool) -> bytes:
    payload = lz4_literals(bgra) if compress else bgra
    header = struct.pack("<HH4fHHHBBI", 1, 0, 0, 0, 0, 0, width, height, 1, 28, 1, 0)
    if compress:  # one COMPRESSED_MIP_SIZE entry: (kind, offset, size) -> (compressed?, sizes offset, count) -> sizes
        extra = struct.pack("<II", 8, 1) + struct.pack("<III", 4, 8, 16) + struct.pack("<III", 1, 8, 1) + struct.pack("<i", len(payload))
    else:
        extra = struct.pack("<II", 8, 0)
    block = header + extra
    resource = struct.pack("<IHHII", 28 + len(block), 12, 1, 8, 1) + b"DATA" + struct.pack("<II", 8, len(block))
    return resource + block + payload


def test_vpk_reads_entries(tmp_path):
    files = {"resource/overviews/de_test.txt": b"hello", "root.txt": b"top", "a/b/c.vtex_c": b"\x01\x02"}
    path = tmp_path / "pak01_dir.vpk"
    path.write_bytes(build_vpk(files))
    vpk = Vpk(path)
    assert {name: vpk.read(name) for name in files} == files
    assert "RESOURCE/overviews/de_test.txt" in vpk
    assert vpk.find("overviews/") == ["resource/overviews/de_test.txt"]


def test_lz4_overlapping_match():
    # literals "ab", then copy 6 bytes from 2 back -> "abababab"
    assert lz4_block_decompress(bytes([0x22]) + b"ab" + b"\x02\x00", 8) == b"abababab"
    with pytest.raises(VtexError):
        lz4_block_decompress(bytes([0x22]) + b"ab" + b"\x02\x00", 9)


@pytest.mark.parametrize("compress", [False, True])
def test_decode_bgra_texture(compress):
    bgra = bytes([10, 20, 30, 255]) * 4 + bytes([1, 2, 3, 128]) * 4  # 4x2, BGRA
    tex = decode_vtex(build_vtex(4, 2, bgra, compress))
    assert (tex.width, tex.height) == (4, 2)
    assert tex.rgba[:4] == bytes([30, 20, 10, 255]) and tex.rgba[-4:] == bytes([3, 2, 1, 128])


def test_overview_levels_and_transform():
    ov = parse_overview(NUKE, "de_nuke")
    assert (ov.pos_x, ov.pos_y, ov.scale) == (-3453, 2887, 7)
    assert ov.to_radar(-3453 + 700, 2887 - 1400) == (100, 200)
    assert ov.level_for(0) == "default" and ov.level_for(-600) == "lower"
    flat = parse_overview('"de_x" { "pos_x" "0" "pos_y" "0" "scale" "1" }', "de_x")
    assert [lv.name for lv in flat.levels] == ["default"] and flat.level_for(-1e6) == "default"


def test_write_png_round_trips_through_cairo(tmp_path):
    path = tmp_path / "t.png"
    write_png(path, 2, 1, bytes([255, 0, 0, 255, 0, 0, 255, 255]))
    surface = cairo.ImageSurface.create_from_png(str(path))
    assert (surface.get_width(), surface.get_height()) == (2, 1)
    b, g, r, a = surface.get_data()[0:4]  # cairo stores premultiplied BGRA on little-endian
    assert (r, g, b, a) == (255, 0, 0, 255)


def test_frame_timing_matches_hlae():
    # HLAE at 60 fps, record start at 12033, end at 12352: 300 frames; frame 0 shows ~12034.07 and
    # frame 299 ~12353 (docs/RESEARCH.md section 10)
    assert frame_count(12033, 12353, 60, 64) == 300
    assert frame_tick(0, 12033, 60, 64) == pytest.approx(12034.07, abs=0.01)
    assert frame_tick(299, 12033, 60, 64) == pytest.approx(12353.0, abs=0.01)


def test_lerp_angle_takes_the_short_way():
    assert lerp_angle(170, -170, 0.5) in (180.0, -180.0)
    assert lerp_angle(-10, 10, 0.25) == pytest.approx(-5)


# ------------------------------------------------------------------ scene

def _scene(tmp_dir, size=(640, 360), fps=30):
    radar = tmp_dir / "radar.png"
    write_png(radar, 1024, 1024, bytes([60, 60, 60, 255]) * (1024 * 1024))
    overview = Overview("de_test", 0.0, 4096.0, 4.0, (Level("default", -math.inf, math.inf),))
    t1, c1 = (2000.0, 2000.0, 0.0), (2600.0, 2000.0, 0.0)
    players = {}
    for tick in range(0, 641):
        alive = tick < 320
        players[tick] = {
            "t1": PlayerFrame("t1", "t1", T, *t1, 0.0, True),
            "c1": PlayerFrame("c1", "c1", CT, *c1, 180.0, alive),
        }
    kill = Kill(tick=320, round=1, victim="c1", victim_name="c1", victim_team=CT, attacker="t1", attacker_name="t1",
                attacker_team=T, weapon="ak47", headshot=True, attacker_pos=t1, victim_pos=c1)
    rnd = Round(1, 0, 0, 2000, T, "bomb_exploded", {"t1": T, "c1": CT})
    match = Match("x.dem", "de_test", 64, "", {"t1": Player("t1", "t1"), "c1": Player("c1", "c1")}, [rnd], [kill])
    highlight = detect(match)[0]
    timeline = Timeline(highlight.start_tick, highlight.end_tick, players, [], [])
    scene = TacticalScene(match, highlight, timeline, MapData(overview, {"default": radar}), RenderSettings(*size, fps))
    return scene, t1, c1


def _pixel(path, x, y):
    surface = cairo.ImageSurface.create_from_png(str(path))
    i = int(y) * surface.get_stride() + int(x) * 4
    b, g, r, _ = surface.get_data()[i : i + 4]
    return r, g, b


def test_scene_draws_players_in_team_colours(tmp_path):
    scene, t1, _ = _scene(tmp_path)
    out = tmp_path / "still.png"
    render_still(scene, 0, out)
    x, y = scene.view.point(t1[0], t1[1])
    r, g, b = _pixel(out, x, y)
    er, eg, eb = (round(c * 255) for c in TEAM_RGB[T])
    assert abs(r - er) < 30 and abs(g - eg) < 30 and abs(b - eb) < 30


def test_view_keeps_the_action_on_screen(tmp_path):
    scene, t1, c1 = _scene(tmp_path)
    for pos in (t1, c1):
        x, y = scene.view.point(pos[0], pos[1])
        assert 0 < x < 640 and 0 < y < 360


@pytest.mark.skipif(not shutil.which("ffmpeg") or not shutil.which("ffprobe"), reason="ffmpeg not on PATH")
def test_render_video_writes_every_frame(tmp_path):
    scene, _, _ = _scene(tmp_path)
    out = tmp_path / "clip.mp4"
    assert render_video(scene, out, shutil.which("ffmpeg")) == scene.n_frames
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
         "stream=nb_read_frames,width,height", "-of", "json", str(out)], capture_output=True, text=True, check=True,
    )
    stream = json.loads(probe.stdout)["streams"][0]
    assert (int(stream["nb_read_frames"]), stream["width"], stream["height"]) == (scene.n_frames, 640, 360)
