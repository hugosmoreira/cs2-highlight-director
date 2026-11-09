"""Highlight detection and scoring.

Standalone: the input is a cs2hd.model.Match (any parser can build one), the output is a list of
Highlight objects or a versioned JSON document (SCHEMA). No parser, game or file I/O here.

Rules (thresholds and weights come from Settings):
- A highlight is one player's kills in one round. Kills more than merge_gap_seconds apart become
  separate highlights, except in rounds with keep_together_min_kills or more kills (so an ace is
  one highlight) and during a won clutch, which always stay together.
- Score = weighted sum of kills, per-kill specials (headshot, wallbang, ...), multi-kill size,
  quick succession, won clutch (base + per enemy), opening kill and round-winning kill.
- Kills after the round is decided (exit frags) stay in the clip but only add exit_kill each:
  no multi-kill, quick-succession or special bonus.
- Clip = first kill - pre_seconds .. last kill + post_seconds, clamped to the round.
- Teamkills, suicides and world deaths never count.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import asdict, dataclass, field, fields

from .model import CT, TEAM_NAMES, T, Kill, Match, Round

SCHEMA = "cs2hd.highlights/1"

DEFAULT_WEIGHTS: dict[str, float] = {
    "kill": 1.0,
    "headshot": 0.3,
    "wallbang": 1.5,
    "through_smoke": 1.0,
    "noscope": 2.0,
    "blind": 1.5,
    "airborne": 1.5,
    "long_distance": 0.5,
    "knife": 3.0,
    "zeus": 2.0,
    "collateral": 2.0,
    "opening_kill": 0.5,
    "round_winning_kill": 0.5,
    "exit_kill": 0.3,
    "multikill_2": 1.0,
    "multikill_3": 3.0,
    "multikill_4": 6.0,
    "multikill_5": 10.0,
    "rapid": 2.0,
    "clutch_base": 1.0,
    "clutch_per_enemy": 2.0,
}

ELIMINATION_REASONS = {"t_killed", "ct_killed"}
# Several deaths from one of these on the same tick are not a collateral (one bullet, two kills).
AREA_DAMAGE = {"hegrenade", "inferno", "molotov", "incgrenade", "planted_c4", "world"}


@dataclass
class Settings:
    pre_seconds: float = 3.0
    post_seconds: float = 2.0
    merge_gap_seconds: float = 15.0
    keep_together_min_kills: int = 3
    rapid_window_seconds: float = 5.0
    rapid_min_kills: int = 3
    long_distance_m: float = 35.0
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))

    @classmethod
    def from_dict(cls, data: dict) -> Settings:
        """Build from the [highlights] config table; unknown keys are errors (they are typos)."""
        data = dict(data)
        overrides = data.pop("weights", {}) or {}
        unknown = sorted(set(overrides) - set(DEFAULT_WEIGHTS))
        if unknown:
            raise ValueError(f"unknown [highlights.weights] keys: {', '.join(unknown)}")
        allowed = {f.name for f in fields(cls)} - {"weights"}
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ValueError(f"unknown [highlights] keys: {', '.join(unknown)}")
        weights = dict(DEFAULT_WEIGHTS) | {k: float(v) for k, v in overrides.items()}
        return cls(**data, weights=weights)


@dataclass
class Clutch:
    player: str
    team: int
    vs: int
    start_tick: int  # the death that left `player` alone
    won: bool


@dataclass
class HighlightKill:
    kill: Kill
    flags: list[str]


@dataclass
class Highlight:
    id: str
    round: int
    player: str
    player_name: str
    team: int
    start_tick: int
    end_tick: int
    round_freeze_end_tick: int
    kills: list[HighlightKill]
    score: float
    breakdown: dict[str, float]
    tags: list[str]
    clutch_vs: int | None
    round_kills: int


FLAG_LABELS = {
    "headshot": "HS",
    "wallbang": "wallbang",
    "through_smoke": "smoke",
    "noscope": "noscope",
    "blind": "blind",
    "airborne": "airborne",
    "long_distance": "long",
    "knife": "knife",
    "zeus": "zeus",
    "collateral": "collateral",
    "opening_kill": "opening",
    "round_winning_kill": "round win",
}


def summary(h: Highlight) -> str:
    """Short human description, e.g. '4K, 1v2 clutch, 3x HS, round win'."""
    n = sum(1 for hk in h.kills if "after_round_end" not in hk.flags)
    exits = len(h.kills) - n
    parts = []
    if n >= 2:
        parts.append("ACE" if n == 5 else f"{n}K")
    if exits:
        parts.append(f"+{exits} after round end")
    if h.round_kills > n:
        parts.append(f"part of {h.round_kills}K round")
    if h.clutch_vs:
        parts.append(f"1v{h.clutch_vs} clutch")
    rapid = next((t for t in h.tags if t.startswith("rapid_")), None)
    if rapid:
        parts.append(f"{rapid.split('_')[1]} kills fast")
    counts = Counter(f for hk in h.kills for f in hk.flags)
    for flag, label in FLAG_LABELS.items():
        if counts[flag]:
            parts.append(f"{counts[flag]}x {label}" if counts[flag] > 1 else label)
    return ", ".join(parts)


def kill_flags(kill: Kill, settings: Settings) -> list[str]:
    """Specials that can be read from the kill event alone."""
    flags = []
    if kill.headshot:
        flags.append("headshot")
    if kill.penetrated > 0:
        flags.append("wallbang")
    if kill.through_smoke:
        flags.append("through_smoke")
    if kill.noscope:
        flags.append("noscope")
    if kill.attacker_blind:
        flags.append("blind")
    if kill.attacker_airborne:
        flags.append("airborne")
    if kill.distance_m >= settings.long_distance_m:
        flags.append("long_distance")
    weapon = kill.weapon.lower()
    if "knife" in weapon or "bayonet" in weapon:
        flags.append("knife")
    if weapon == "taser":
        flags.append("zeus")
    return flags


def find_clutches(rnd: Round, deaths: list[Kill]) -> list[Clutch]:
    """Replay the round's deaths from the freeze-end roster; a team's last player is in a 1vX."""
    alive = dict(rnd.alive_at_freeze_end)
    clutches: dict[int, Clutch] = {}
    for death in deaths:
        if death.tick > rnd.end_tick:
            break
        alive.pop(death.victim, None)
        counts = Counter(alive.values())
        for team, enemy in ((T, CT), (CT, T)):
            if team in clutches or counts[team] != 1 or counts[enemy] < 1:
                continue
            player = next(sid for sid, t in alive.items() if t == team)
            clutches[team] = Clutch(player, team, counts[enemy], death.tick, rnd.winner == team)
    return list(clutches.values())


def _max_in_window(ticks: list[int], window: int) -> int:
    best = 0
    first = 0
    for last, tick in enumerate(ticks):
        while tick - ticks[first] > window:
            first += 1
        best = max(best, last - first + 1)
    return best


def detect(match: Match, settings: Settings | None = None, player: str | None = None) -> list[Highlight]:
    """Highlights of one player (SteamID64) or of everyone (player=None), best score first."""
    settings = settings or Settings()
    w = settings.weights
    tr = match.tickrate
    gap = round(settings.merge_gap_seconds * tr)
    rapid_window = round(settings.rapid_window_seconds * tr)

    by_round: dict[int, list[Kill]] = {}
    for kill in match.kills:
        by_round.setdefault(kill.round, []).append(kill)

    highlights: list[Highlight] = []
    for index, rnd in enumerate(match.rounds):
        deaths = by_round.get(rnd.number, [])
        next_start = match.rounds[index + 1].start_tick if index + 1 < len(match.rounds) else None
        player_kills = [k for k in deaths if k.is_player_kill]

        flags = {id(k): kill_flags(k, settings) for k in player_kills}
        in_round = [k for k in deaths if k.tick <= rnd.end_tick]
        opening = next((k for k in in_round if k.is_player_kill), None)
        if opening is not None:
            flags[id(opening)].append("opening_kill")
        if rnd.reason in ELIMINATION_REASONS and in_round:
            last = in_round[-1]
            if last.is_player_kill and last.attacker_team == rnd.winner:
                flags[id(last)].append("round_winning_kill")
        seen_shots: set[tuple] = set()
        for k in player_kills:  # extra victims of one bullet: same tick, attacker and weapon
            if k.tick > rnd.end_tick:
                flags[id(k)].append("after_round_end")
            if k.weapon in AREA_DAMAGE:
                continue
            shot = (k.tick, k.attacker, k.weapon)
            if shot in seen_shots:
                flags[id(k)].append("collateral")
            seen_shots.add(shot)

        won = {c.player: c for c in find_clutches(rnd, deaths) if c.won}

        attackers = sorted({k.attacker for k in player_kills if player is None or k.attacker == player})
        for attacker in attackers:
            kills = [k for k in player_kills if k.attacker == attacker]
            clutch = won.get(attacker)

            def in_clutch(k: Kill, clutch: Clutch | None = clutch) -> bool:
                return clutch is not None and clutch.start_tick <= k.tick <= rnd.end_tick

            together = len(kills) >= settings.keep_together_min_kills
            groups: list[list[Kill]] = []
            for k in kills:
                prev = groups[-1][-1] if groups else None
                if prev is not None and (
                    together or k.tick - prev.tick <= gap or (in_clutch(k) and in_clutch(prev))
                ):
                    groups[-1].append(k)
                else:
                    groups.append([k])

            for part, group in enumerate(groups, start=1):
                # Exit frags after the round is decided stay in the clip but score as exit kills only.
                live = [k for k in group if k.tick <= rnd.end_tick]
                breakdown: Counter[str] = Counter()
                breakdown["kill"] = w["kill"] * len(live)
                breakdown["exit_kill"] = w["exit_kill"] * (len(group) - len(live))
                for k in live:
                    for flag in flags[id(k)]:
                        breakdown[flag] += w[flag]
                tags = []
                n = len(live)
                if n >= 2:
                    key = f"multikill_{min(n, 5)}"
                    breakdown[key] = w[key]
                    tags.append(key)
                rapid = _max_in_window([k.tick for k in live], rapid_window)
                if rapid >= settings.rapid_min_kills:
                    breakdown["rapid"] = w["rapid"]
                    tags.append(f"rapid_{rapid}")
                clutch_vs = None
                if clutch is not None and any(in_clutch(k) for k in group):
                    clutch_vs = clutch.vs
                    breakdown["clutch"] = w["clutch_base"] + w["clutch_per_enemy"] * clutch.vs
                    tags.append(f"clutch_1v{clutch.vs}")
                tags += sorted({f for k in group for f in flags[id(k)]})

                first, last = group[0], group[-1]
                start = max(rnd.start_tick, first.tick - round(settings.pre_seconds * tr))
                end = last.tick + round(settings.post_seconds * tr)
                if next_start is not None:
                    end = min(end, next_start - 1)
                suffix = f"_{part}" if len(groups) > 1 else ""
                highlights.append(
                    Highlight(
                        id=f"r{rnd.number:02d}_{attacker}{suffix}",
                        round=rnd.number,
                        player=attacker,
                        player_name=first.attacker_name,
                        team=first.attacker_team or 0,
                        start_tick=start,
                        end_tick=end,
                        round_freeze_end_tick=rnd.freeze_end_tick,
                        kills=[HighlightKill(k, flags[id(k)]) for k in group],
                        score=round(sum(breakdown.values()), 2),
                        breakdown={k: round(v, 2) for k, v in breakdown.items() if v},
                        tags=tags,
                        clutch_vs=clutch_vs,
                        round_kills=sum(1 for k in kills if k.tick <= rnd.end_tick),
                    )
                )
    return sorted(highlights, key=lambda h: (-h.score, h.start_tick))


def _team(team: int | None) -> str | None:
    return TEAM_NAMES.get(team) if team is not None else None


def demo_json(match: Match) -> dict:
    return {
        "path": match.demo_path,
        "map": match.map_name,
        "server": match.server_name,
        "tickrate": match.tickrate,
        "rounds": len(match.rounds),
    }


def highlight_json(h: Highlight, rank: int, tickrate: int) -> dict:
    """One highlight as it appears in the JSON outputs (also embedded in each capture's highlight.json)."""
    return {
        "id": h.id,
        "rank": rank,
        "round": h.round,
        "player": {"steamid": h.player, "name": h.player_name, "team": _team(h.team)},
        "score": h.score,
        "summary": summary(h),
        "score_breakdown": h.breakdown,
        "tags": h.tags,
        "clutch": {"vs": h.clutch_vs} if h.clutch_vs else None,
        "round_kills": h.round_kills,
        "start_tick": h.start_tick,
        "end_tick": h.end_tick,
        "duration_s": round((h.end_tick - h.start_tick) / tickrate, 3),
        "round_freeze_end_tick": h.round_freeze_end_tick,
        "kills": [
            {
                "tick": hk.kill.tick,
                "offset_s": round((hk.kill.tick - h.start_tick) / tickrate, 3),
                "victim": {"steamid": hk.kill.victim, "name": hk.kill.victim_name, "team": _team(hk.kill.victim_team)},
                "weapon": hk.kill.weapon,
                "flags": hk.flags,
                "distance_m": round(hk.kill.distance_m, 2),
                "attacker_pos": hk.kill.attacker_pos,
                "attacker_pitch_yaw": hk.kill.attacker_pitch_yaw,
                "victim_pos": hk.kill.victim_pos,
                "victim_pitch_yaw": hk.kill.victim_pitch_yaw,
            }
            for hk in h.kills
        ],
    }


def to_json(match: Match, highlights: list[Highlight], settings: Settings, player: str | None) -> dict:
    """The stable, documented output of this module (SCHEMA)."""
    return {
        "schema": SCHEMA,
        "demo": demo_json(match),
        "player": player,
        "settings": asdict(settings),
        "highlights": [highlight_json(h, rank, match.tickrate) for rank, h in enumerate(highlights, start=1)],
    }
