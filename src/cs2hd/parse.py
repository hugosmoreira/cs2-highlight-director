"""demoparser2 -> cs2hd.model.Match. The only module that uses the parser library."""

from __future__ import annotations

import math
from bisect import bisect_right
from pathlib import Path

from demoparser2 import DemoParser

from .model import CT, Effect, GrenadePath, Kill, Match, Player, PlayerFrame, Round, T, Timeline

TICKRATE = 64  # CS2 matchmaking, FACEIT and community servers all run 64 tick
_WINNER = {"T": T, "CT": CT}
_POSE = ["X", "Y", "Z", "pitch", "yaw", "team_num"]
_PROJECTILES = {
    "CSmokeGrenadeProjectile": "smoke",
    "CFlashbangProjectile": "flash",
    "CHEGrenadeProjectile": "he",
    "CMolotovProjectile": "molotov",
    "CDecoyProjectile": "decoy",
}
# Fallback lifetimes when the matching "expired" event is missing (round ended first).
_SMOKE_TICKS = 20 * TICKRATE
_FIRE_TICKS = 7 * TICKRATE
_BOMB_TICKS = 40 * TICKRATE
_FLASH_TICKS = TICKRATE // 3
_HE_TICKS = TICKRATE // 2


class DemoParseError(Exception):
    pass


def steamid(value: object) -> str | None:
    """SteamID64 as a string; None for missing values and unresolved bots (0)."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    text = str(int(value)) if isinstance(value, float) else str(value).strip()
    return None if text in ("", "0", "nan", "None") else text


def _num(value: object) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return None if math.isnan(number) else number


def _int(value: object) -> int | None:
    number = _num(value)
    return None if number is None else int(number)


def _pose(row: dict, prefix: str) -> tuple[tuple[float, float, float] | None, tuple[float, float] | None]:
    xyz = [_num(row.get(f"{prefix}_{axis}")) for axis in ("X", "Y", "Z")]
    angles = [_num(row.get(f"{prefix}_{name}")) for name in ("pitch", "yaw")]
    pos = tuple(round(v, 2) for v in xyz) if None not in xyz else None
    ang = tuple(round(v, 2) for v in angles) if None not in angles else None
    return pos, ang  # type: ignore[return-value]


def _event(parser: DemoParser, name: str, **kwargs):
    """The event as a DataFrame, or None if the demo has none of it."""
    try:
        df = parser.parse_event(name, **kwargs)
    except Exception:  # demoparser2 raises on events missing from the demo
        return None
    if not hasattr(df, "columns"):  # and returns an empty list for some of them
        return None
    return None if len(df) == 0 else df


def _event_ticks(parser: DemoParser, name: str) -> list[int]:
    df = _event(parser, name)
    return sorted(int(t) for t in df["tick"]) if df is not None else []


def _rounds(parser: DemoParser) -> list[Round]:
    ends = _event(parser, "round_end")
    if ends is None:
        raise DemoParseError("no round_end events - not a match demo, or the demo is cut short")
    prestarts = _event_ticks(parser, "round_prestart")
    freeze_ends = _event_ticks(parser, "round_freeze_end")

    partial = []
    prev_end = -1
    for row in ends.sort_values("tick").to_dict("records"):
        end = int(row["tick"])
        number = _int(row.get("round"))
        freeze = max((t for t in freeze_ends if prev_end < t <= end), default=None)
        if freeze is None or number is None or number < 1:  # restarts / warmup end
            prev_end = end
            continue
        start = max((t for t in prestarts if prev_end < t <= freeze), default=freeze)
        partial.append((number, start, freeze, end, _WINNER.get(str(row.get("winner"))), str(row.get("reason"))))
        prev_end = end

    alive = _alive_at(parser, [p[2] for p in partial])
    return [Round(n, s, f, e, w, r, alive.get(f, {})) for n, s, f, e, w, r in partial]


def _alive_at(parser: DemoParser, ticks: list[int]) -> dict[int, dict[str, int]]:
    if not ticks:
        return {}
    df = parser.parse_ticks(["is_alive", "team_num"], ticks=ticks)
    out: dict[int, dict[str, int]] = {}
    for row in df.to_dict("records"):
        sid = steamid(row.get("steamid"))
        team = _int(row.get("team_num"))
        if sid and bool(row.get("is_alive")) and team in (T, CT):
            out.setdefault(int(row["tick"]), {})[sid] = team
    return out


def _kills(parser: DemoParser, rounds: list[Round]) -> list[Kill]:
    deaths = _event(parser, "player_death", player=_POSE, other=["is_warmup_period"])
    if deaths is None:
        return []
    starts = [r.start_tick for r in rounds]
    kills = []
    for row in deaths.sort_values("tick").to_dict("records"):
        if bool(row.get("is_warmup_period")):
            continue
        tick = int(row["tick"])
        index = bisect_right(starts, tick) - 1
        victim = steamid(row.get("user_steamid"))
        if index < 0 or victim is None:  # before the first round, or an unresolved bot
            continue
        attacker_pos, attacker_angles = _pose(row, "attacker")
        victim_pos, victim_angles = _pose(row, "user")
        kills.append(
            Kill(
                tick=tick,
                round=rounds[index].number,
                victim=victim,
                victim_name=str(row.get("user_name") or ""),
                victim_team=_int(row.get("user_team_num")) or 0,
                attacker=steamid(row.get("attacker_steamid")),
                attacker_name=str(row.get("attacker_name") or ""),
                attacker_team=_int(row.get("attacker_team_num")),
                weapon=str(row.get("weapon") or ""),
                assister=steamid(row.get("assister_steamid")),
                headshot=bool(row.get("headshot")),
                penetrated=_int(row.get("penetrated")) or 0,
                through_smoke=bool(row.get("thrusmoke")),
                noscope=bool(row.get("noscope")),
                attacker_blind=bool(row.get("attackerblind")),
                attacker_airborne=bool(row.get("attackerinair")),
                distance_m=_num(row.get("distance")) or 0.0,
                attacker_pos=attacker_pos,
                attacker_pitch_yaw=attacker_angles,
                victim_pos=victim_pos,
                victim_pitch_yaw=victim_angles,
            )
        )
    return kills


def _records(parser: DemoParser, name: str, **kwargs) -> list[dict]:
    df = _event(parser, name, **kwargs)
    return df.to_dict("records") if df is not None else []


def _spans(parser: DemoParser, start_event: str, end_event: str, kind: str, default: int) -> list[Effect]:
    """Effects that start and end with events sharing an entityid (smokes, fires)."""
    ends: dict[int, list[int]] = {}
    for row in _records(parser, end_event):
        ends.setdefault(int(row["entityid"]), []).append(int(row["tick"]))
    effects = []
    for row in _records(parser, start_event):
        start = int(row["tick"])
        end = min((t for t in ends.get(int(row["entityid"]), []) if t >= start), default=start + default)
        effects.append(
            Effect(kind, float(row["x"]), float(row["y"]), float(row["z"]), start, end, steamid(row.get("user_steamid")))
        )
    return effects


def _effects(parser: DemoParser) -> list[Effect]:
    effects = _spans(parser, "smokegrenade_detonate", "smokegrenade_expired", "smoke", _SMOKE_TICKS)
    effects += _spans(parser, "inferno_startburn", "inferno_expire", "fire", _FIRE_TICKS)
    for event, kind, length in (("flashbang_detonate", "flash", _FLASH_TICKS), ("hegrenade_detonate", "he", _HE_TICKS)):
        for row in _records(parser, event):
            tick = int(row["tick"])
            effects.append(
                Effect(kind, float(row["x"]), float(row["y"]), float(row["z"]), tick, tick + length,
                       steamid(row.get("user_steamid")))
            )
    done = sorted(int(r["tick"]) for e in ("bomb_defused", "bomb_exploded") for r in _records(parser, e))
    for row in _records(parser, "bomb_planted", player=["X", "Y", "Z"]):
        tick = int(row["tick"])
        end = next((t for t in done if t >= tick), tick + _BOMB_TICKS)
        effects.append(
            Effect("bomb", float(row["user_X"]), float(row["user_Y"]), float(row["user_Z"]), tick, end,
                   steamid(row.get("user_steamid")))
        )
    return effects


def _grenades(parser: DemoParser, start_tick: int, end_tick: int) -> list[GrenadePath]:
    df = parser.parse_grenades()
    df = df[(df["tick"] >= start_tick) & (df["tick"] <= end_tick) & df["grenade_type"].isin(list(_PROJECTILES))]
    df = df.dropna(subset=["x", "y", "z"])
    paths: dict[int, tuple[str, str | None, list]] = {}
    for row in df.sort_values("tick").to_dict("records"):
        key = int(row["grenade_entity_id"])
        if key not in paths:
            paths[key] = (_PROJECTILES[row["grenade_type"]], steamid(row.get("steamid")), [])
        paths[key][2].append((int(row["tick"]), float(row["x"]), float(row["y"]), float(row["z"])))
    return [GrenadePath(kind, thrower, tuple(points)) for kind, thrower, points in paths.values()]


def player_slots(path: Path | str, ticks: list[int]) -> dict[int, dict[str, int]]:
    """tick -> SteamID64 -> slot for `spec_player <slot>` (user_id + 1, as CS Demo Manager does; verified in-game)."""
    try:
        df = DemoParser(str(path)).parse_ticks(["user_id"], ticks=sorted(set(ticks)))
    except Exception as e:
        raise DemoParseError(f"cannot read player slots from {Path(path).name}: {e}") from e
    slots: dict[int, dict[str, int]] = {}
    for row in df.to_dict("records"):
        sid, user_id = steamid(row.get("steamid")), _int(row.get("user_id"))
        if sid and user_id is not None:
            slots.setdefault(int(row["tick"]), {})[sid] = (user_id & 0xFF) + 1
    return slots


def parse_timeline(path: Path | str, start_tick: int, end_tick: int) -> Timeline:
    """Player positions, grenades in flight and active utility for start_tick..end_tick (inclusive)."""
    path = Path(path)
    try:
        parser = DemoParser(str(path))
        df = parser.parse_ticks(
            ["X", "Y", "Z", "yaw", "is_alive", "team_num"], ticks=list(range(start_tick, end_tick + 1))
        )
        grenades = _grenades(parser, start_tick, end_tick)
        effects = [e for e in _effects(parser) if e.start_tick <= end_tick and e.end_tick >= start_tick]
    except Exception as e:
        raise DemoParseError(f"cannot read ticks {start_tick}-{end_tick} of {path.name}: {e}") from e

    players: dict[int, dict[str, PlayerFrame]] = {}
    for row in df.to_dict("records"):
        sid = steamid(row.get("steamid"))
        team = _int(row.get("team_num"))
        x, y, z, yaw = (_num(row.get(k)) for k in ("X", "Y", "Z", "yaw"))
        if sid is None or team not in (T, CT) or None in (x, y, z):
            continue
        players.setdefault(int(row["tick"]), {})[sid] = PlayerFrame(
            sid, str(row.get("name") or ""), team, x, y, z, yaw or 0.0, bool(row.get("is_alive"))  # type: ignore[arg-type]
        )
    return Timeline(start_tick, end_tick, players, grenades, effects)


def parse_demo(path: Path | str) -> Match:
    path = Path(path)
    if not path.is_file():
        raise DemoParseError(f"demo not found: {path}")
    try:
        parser = DemoParser(str(path))
        header = parser.parse_header()
        rounds = _rounds(parser)
        kills = _kills(parser, rounds)
        info = parser.parse_player_info()
    except DemoParseError:
        raise
    except Exception as e:  # demoparser2 raises plain Exceptions with its own messages
        raise DemoParseError(f"cannot parse {path.name}: {e}") from e

    players = {}
    for row in info.to_dict("records"):
        sid = steamid(row.get("steamid"))
        if sid:
            players[sid] = Player(sid, str(row.get("name") or ""))
    for k in kills:  # players who left before the end are missing from player_info
        if k.attacker and k.attacker not in players:
            players[k.attacker] = Player(k.attacker, k.attacker_name)
        if k.victim not in players:
            players[k.victim] = Player(k.victim, k.victim_name)

    return Match(
        demo_path=str(path),
        map_name=str(header.get("map_name", "")),
        tickrate=TICKRATE,
        server_name=str(header.get("server_name", "")),
        players=players,
        rounds=rounds,
        kills=kills,
    )
