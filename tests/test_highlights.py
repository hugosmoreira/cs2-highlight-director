"""Highlight rules on small hand-built matches (no demo needed)."""

import json

import pytest

from cs2hd.highlights import Settings, detect, kill_flags, summary, to_json
from cs2hd.model import CT, Kill, Match, Player, Round, T

TR = 64
TS = [f"t{i}" for i in range(1, 6)]
CTS = [f"c{i}" for i in range(1, 6)]
FULL = {**{s: T for s in TS}, **{s: CT for s in CTS}}


def kill(tick, attacker, victim, rnd=1, weapon="ak47", **kw):
    team = {**FULL, None: None}
    return Kill(
        tick=tick, round=rnd, victim=victim, victim_name=victim, victim_team=team[victim],
        attacker=attacker, attacker_name=attacker or "", attacker_team=team[attacker], weapon=weapon, **kw,
    )


def make_round(number=1, start=0, freeze=640, end=20_000, winner=T, reason="bomb_exploded"):
    return Round(number, start, freeze, end, winner, reason, dict(FULL))


def make_match(kills, rounds=None):
    players = {s: Player(s, s) for s in FULL}
    return Match("test.dem", "de_test", TR, "test", players, rounds or [make_round()], sorted(kills, key=lambda k: k.tick))


def only(highlights, player):
    found = [h for h in highlights if h.player == player]
    assert len(found) == 1, found
    return found[0]


def test_close_kills_merge_into_one_scored_highlight():
    match = make_match([kill(1000, "t1", "c1"), kill(1100, "t1", "c2"), kill(1200, "t1", "c3")])
    h = only(detect(match), "t1")
    assert len(h.kills) == 3
    assert "multikill_3" in h.tags and "rapid_3" in h.tags and "opening_kill" in h.tags
    assert h.breakdown == {"kill": 3.0, "multikill_3": 3.0, "rapid": 2.0, "opening_kill": 0.5}
    assert h.score == 8.5


def test_kills_far_apart_split_into_separate_highlights():
    gap = 16 * TR  # merge_gap_seconds is 15
    match = make_match([kill(1000, "t1", "c1"), kill(1000 + gap, "t1", "c2")])
    hs = sorted(detect(match), key=lambda h: h.start_tick)
    assert [h.id for h in hs] == ["r01_t1_1", "r01_t1_2"]
    assert all(h.round_kills == 2 and len(h.kills) == 1 for h in hs)


def test_three_kill_round_stays_one_highlight_despite_gaps():
    gap = 30 * TR
    match = make_match([kill(1000, "t1", "c1"), kill(1000 + gap, "t1", "c2"), kill(1000 + 2 * gap, "t1", "c3")])
    h = only(detect(match), "t1")
    assert len(h.kills) == 3 and h.id == "r01_t1" and "multikill_3" in h.tags


def _clutch_round(winner):
    """t1 is left alone against c1 and c2 at tick 1300 and kills both, 23 s apart."""
    kills = [
        kill(900, "t2", "c4"), kill(950, "t3", "c5"), kill(980, "t4", "c3"),
        kill(1000, "c1", "t2"), kill(1100, "c1", "t3"), kill(1200, "c2", "t4"), kill(1300, "c2", "t5"),
        kill(2000, "t1", "c1"), kill(3500, "t1", "c2"),
    ]
    return make_match(kills, [make_round(end=3500, winner=winner, reason="ct_killed" if winner == T else "t_killed")])


def test_won_clutch_keeps_kills_together_and_scores_per_enemy():
    h = only(detect(_clutch_round(T)), "t1")
    assert len(h.kills) == 2  # despite a 23 s gap
    assert h.clutch_vs == 2 and "clutch_1v2" in h.tags
    assert h.breakdown["clutch"] == 1.0 + 2.0 * 2
    assert "round_winning_kill" in h.kills[-1].flags
    assert h.score == 2 + 1 + 5 + 0.5


def test_lost_clutch_gets_no_bonus():
    hs = [h for h in detect(_clutch_round(CT)) if h.player == "t1"]
    assert hs and all(h.clutch_vs is None and "clutch" not in h.breakdown for h in hs)


def test_opening_kill_goes_to_the_first_kill_of_the_round():
    hs = detect(_clutch_round(T))
    assert "opening_kill" in only(hs, "t2").tags
    assert "opening_kill" not in only(hs, "t1").tags


@pytest.mark.parametrize(
    ("kw", "weapon", "flag"),
    [
        ({"headshot": True}, "ak47", "headshot"),
        ({"penetrated": 1}, "ak47", "wallbang"),
        ({"through_smoke": True}, "ak47", "through_smoke"),
        ({"noscope": True}, "awp", "noscope"),
        ({"attacker_blind": True}, "ak47", "blind"),
        ({"attacker_airborne": True}, "ak47", "airborne"),
        ({"distance_m": 40.0}, "ak47", "long_distance"),
        ({}, "knife_t", "knife"),
        ({}, "bayonet", "knife"),
        ({}, "taser", "zeus"),
    ],
)
def test_kill_flags(kw, weapon, flag):
    assert kill_flags(kill(1000, "t1", "c1", weapon=weapon, **kw), Settings()) == [flag]


def test_plain_kill_has_no_flags():
    assert kill_flags(kill(1000, "t1", "c1", distance_m=10.0), Settings()) == []


def test_collateral_counts_extra_victims_of_one_bullet():
    match = make_match([kill(1000, "t1", "c1", weapon="awp"), kill(1000, "t1", "c2", weapon="awp")])
    h = only(detect(match), "t1")
    assert [hk.flags.count("collateral") for hk in h.kills] == [0, 1]
    assert h.breakdown["collateral"] == 2.0


def test_kills_after_the_round_ends_are_exit_kills():
    rounds = [make_round(end=1300, winner=CT, reason="bomb_defused")]
    match = make_match([kill(1000, "t1", "c1"), kill(1100, "t1", "c2"), kill(1200, "t1", "c3"),
                        kill(1400, "t1", "c4", headshot=True), kill(1500, "t1", "c5")], rounds)
    h = only(detect(match), "t1")
    assert len(h.kills) == 5 and h.round_kills == 3
    assert [("after_round_end" in hk.flags) for hk in h.kills] == [False, False, False, True, True]
    assert "multikill_3" in h.tags and "multikill_5" not in h.tags
    assert h.breakdown["exit_kill"] == 0.6 and "headshot" not in h.breakdown
    assert summary(h).startswith("3K, +2 after round end")


def test_grenade_double_kill_is_not_a_collateral():
    match = make_match([kill(1000, "t1", "c1", weapon="hegrenade"), kill(1000, "t1", "c2", weapon="hegrenade")])
    h = only(detect(match), "t1")
    assert "collateral" not in h.breakdown and "multikill_2" in h.tags


def test_teamkills_suicides_and_world_deaths_never_count():
    match = make_match([
        kill(900, "t1", "t2"),  # teamkill
        kill(950, "t3", "t3", weapon="hegrenade"),  # suicide
        kill(980, None, "t4", weapon="world"),
        kill(1000, "c1", "t1"),
    ])
    hs = detect(match)
    assert [h.player for h in hs] == ["c1"]
    assert "opening_kill" in hs[0].tags


def test_clip_padding_is_clamped_to_the_round():
    rounds = [make_round(1, start=0, freeze=640, end=2000), make_round(2, start=2100, freeze=2700, end=9000)]
    match = make_match([kill(64, "t1", "c1"), kill(2050, "t2", "c2")], rounds)
    hs = {h.player: h for h in detect(match)}
    assert hs["t1"].start_tick == 0  # 3 s before tick 64 would be negative
    assert hs["t1"].end_tick == 64 + 2 * TR
    assert hs["t2"].end_tick == 2099  # post padding stops before round 2 starts


def test_player_filter():
    match = make_match([kill(1000, "t1", "c1"), kill(1100, "c2", "t2")])
    assert [h.player for h in detect(match, player="c2")] == ["c2"]


def test_highlights_are_ranked_by_score():
    match = make_match([kill(1000, "c1", "t1"), kill(5000, "t2", "c2"), kill(5050, "t2", "c3")])
    scores = [h.score for h in detect(match)]
    assert scores == sorted(scores, reverse=True)


def test_settings_from_dict():
    s = Settings.from_dict({"pre_seconds": 5, "weights": {"headshot": 1}})
    assert s.pre_seconds == 5 and s.weights["headshot"] == 1.0 and s.weights["kill"] == 1.0
    with pytest.raises(ValueError, match="headshots"):
        Settings.from_dict({"weights": {"headshots": 1}})
    with pytest.raises(ValueError, match="pre_secs"):
        Settings.from_dict({"pre_secs": 1})


def test_json_document():
    match = make_match([kill(1000, "t1", "c1", headshot=True, attacker_pos=(1.0, 2.0, 3.0))])
    settings = Settings()
    doc = to_json(match, detect(match, settings), settings, "t1")
    json.dumps(doc)  # serialisable
    assert doc["schema"] == "cs2hd.highlights/1"
    h = doc["highlights"][0]
    assert h["rank"] == 1 and h["player"]["team"] == "T"
    assert h["kills"][0]["offset_s"] == 3.0 and h["kills"][0]["flags"] == ["headshot", "opening_kill"]
    assert h["kills"][0]["attacker_pos"] == (1.0, 2.0, 3.0)
