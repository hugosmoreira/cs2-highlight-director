"""Plain data model of a parsed match.

Everything downstream (highlight detection, capture) works on these types only, so the demo
parser can be swapped and other tools can build a Match without demoparser2.
"""

from __future__ import annotations

from dataclasses import dataclass, field

T = 2
CT = 3
TEAM_NAMES = {T: "T", CT: "CT"}

Vec3 = tuple[float, float, float]


@dataclass(frozen=True)
class Player:
    steamid: str
    name: str


@dataclass(frozen=True)
class Round:
    number: int
    start_tick: int  # round_prestart
    freeze_end_tick: int
    end_tick: int  # round_end: the moment the winner is decided
    winner: int | None  # T, CT, or None if unknown
    reason: str  # "t_killed", "ct_killed", "bomb_exploded", "bomb_defused", ...
    alive_at_freeze_end: dict[str, int] = field(default_factory=dict)  # steamid -> team


@dataclass(frozen=True)
class Kill:
    """One player_death event. attacker is None for world, bomb and fall deaths."""

    tick: int
    round: int
    victim: str
    victim_name: str
    victim_team: int
    attacker: str | None
    attacker_name: str
    attacker_team: int | None
    weapon: str
    assister: str | None = None
    headshot: bool = False
    penetrated: int = 0
    through_smoke: bool = False
    noscope: bool = False
    attacker_blind: bool = False
    attacker_airborne: bool = False
    distance_m: float = 0.0
    attacker_pos: Vec3 | None = None
    attacker_pitch_yaw: tuple[float, float] | None = None
    victim_pos: Vec3 | None = None
    victim_pitch_yaw: tuple[float, float] | None = None

    @property
    def is_player_kill(self) -> bool:
        """True if the kill counts for the attacker: not a suicide, world death or teamkill."""
        return (
            self.attacker is not None
            and self.attacker != self.victim
            and self.attacker_team is not None
            and self.attacker_team != self.victim_team
        )


@dataclass(frozen=True)
class PlayerFrame:
    """One player at one tick."""

    steamid: str
    name: str
    team: int
    x: float
    y: float
    z: float
    yaw: float
    alive: bool


@dataclass(frozen=True)
class GrenadePath:
    """A thrown grenade in flight: (tick, x, y, z) points."""

    kind: str  # smoke, flash, he, molotov, decoy
    thrower: str | None
    points: tuple[tuple[int, float, float, float], ...]


@dataclass(frozen=True)
class Effect:
    """Utility and bomb on the map for a time span."""

    kind: str  # smoke, fire, flash, he, bomb
    x: float
    y: float
    z: float
    start_tick: int
    end_tick: int
    owner: str | None = None


@dataclass
class Timeline:
    """Everything that moves during a tick range (for the 2D renderer)."""

    start_tick: int
    end_tick: int
    players: dict[int, dict[str, PlayerFrame]]  # tick -> steamid -> frame
    grenades: list[GrenadePath]
    effects: list[Effect]


@dataclass
class Match:
    demo_path: str
    map_name: str
    tickrate: int
    server_name: str
    players: dict[str, Player]
    rounds: list[Round]  # in order
    kills: list[Kill]  # sorted by tick, warmup removed, every death (also suicides/world)
