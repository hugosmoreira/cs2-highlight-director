"""Parser + highlights against a real demo: set [dev] test_demo in config.toml (skipped otherwise)."""

import re
from pathlib import Path

import pytest

from cs2hd.cli import main
from cs2hd.config import load_config
from cs2hd.highlights import detect
from cs2hd.maps import load_map
from cs2hd.parse import parse_demo, parse_timeline
from cs2hd.steam import cs2_dir
from cs2hd.tactical import RenderSettings, TacticalScene, render_still

CONFIG_FILE = Path(__file__).parents[1] / "config.toml"
CONFIG = load_config(CONFIG_FILE) if CONFIG_FILE.is_file() else None
DEMO = CONFIG.test_demo if CONFIG else None

pytestmark = pytest.mark.skipif(
    DEMO is None or not DEMO.is_file(), reason="no [dev] test_demo in config.toml"
)


@pytest.fixture(scope="module")
def match():
    return parse_demo(DEMO)


def test_rounds_are_consistent(match):
    assert match.map_name and match.rounds
    numbers = [r.number for r in match.rounds]
    assert numbers == sorted(numbers) and len(set(numbers)) == len(numbers)
    for r in match.rounds:
        assert r.start_tick <= r.freeze_end_tick <= r.end_tick
        assert r.winner is not None
    full = [r for r in match.rounds if len(r.alive_at_freeze_end) == 10]
    assert len(full) >= len(match.rounds) * 0.8  # 5v5 at freeze end in nearly every round


def test_every_kill_is_inside_its_round(match):
    bounds = {r.number: r for r in match.rounds}
    starts = sorted(r.start_tick for r in match.rounds)
    assert match.kills
    for k in match.kills:
        assert k.tick >= bounds[k.round].start_tick
        later = [s for s in starts if s > bounds[k.round].start_tick]
        assert not later or k.tick < later[0]


def test_steamids_are_exact(match):
    # A float round-trip would corrupt 17-digit SteamIDs; they must stay exact strings.
    for sid in list(match.players) + [k.attacker for k in match.kills if k.attacker]:
        assert re.fullmatch(r"7656119\d{10}", sid), sid


def test_all_player_kills_end_up_in_highlights(match):
    highlights = detect(match, CONFIG.highlights)
    assert sum(len(h.kills) for h in highlights) == sum(1 for k in match.kills if k.is_player_kill)
    for h in highlights:
        assert h.start_tick <= h.kills[0].kill.tick <= h.kills[-1].kill.tick <= h.end_tick


def test_configured_player_has_highlights(match):
    if CONFIG.steamid64 not in match.players:
        pytest.skip("configured steamid64 did not play in the test demo")
    highlights = detect(match, CONFIG.highlights, CONFIG.steamid64)
    assert highlights and {h.player for h in highlights} == {CONFIG.steamid64}


def test_tactical_still_from_the_real_radar(match, tmp_path):
    cs2 = CONFIG.cs2_dir or cs2_dir()
    if cs2 is None:
        pytest.skip("CS2 install not found")
    highlight = detect(match, CONFIG.highlights)[0]
    map_data = load_map(match.map_name, cs2, tmp_path / "cache")
    assert all(p.is_file() for p in map_data.radars.values())
    timeline = parse_timeline(DEMO, highlight.start_tick, highlight.end_tick)
    assert timeline.players and min(timeline.players) == highlight.start_tick
    scene = TacticalScene(match, highlight, timeline, map_data, RenderSettings(960, 540, 30))
    render_still(scene, scene.preview_frame(), tmp_path / "still.png")
    assert (tmp_path / "still.png").stat().st_size > 10_000


def test_cli(capsys, tmp_path):
    out = tmp_path / "h.json"
    assert main(["--config", str(CONFIG_FILE), "highlights", str(DEMO), "--all", "--top", "5", "--json", str(out)]) == 0
    text = capsys.readouterr().out
    assert "highlights" in text and out.is_file()
