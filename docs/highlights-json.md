# Highlights JSON (`cs2hd.highlights/1`)

`cs2hd highlights <demo> --json <file>` writes this document. It is produced by `cs2hd.highlights.to_json`, which only needs a `cs2hd.model.Match`, so other tools can reuse the detector without the CLI. Ticks are demo ticks: the same numbers HLAE's `mirv_cmd addAtTick` and the in-game tick counter use (verified in docs/RESEARCH.md §10).

```jsonc
{
  "schema": "cs2hd.highlights/1",
  "demo": { "path": "...dem", "map": "de_dust2", "server": "...", "tickrate": 64, "rounds": 23 },
  "player": "76561198000000000",          // null when every player was analysed
  "settings": { "pre_seconds": 3.0, "...": "...", "weights": { "kill": 1.0, "...": "..." } },
  "highlights": [
    {
      "id": "r14_76561198000000000",       // r<round>_<steamid>[_<part>] - stable across score changes
      "rank": 1,
      "round": 14,
      "player": { "steamid": "...", "name": "player1", "team": "T" },
      "score": 15.3,
      "summary": "ACE, HS",               // human-readable, same text as the CLI
      "score_breakdown": { "kill": 5.0, "multikill_5": 10.0, "headshot": 0.3 },
      "tags": ["multikill_5", "headshot"], // also rapid_<n>, clutch_1v<x>, and every kill flag present
      "clutch": null,                      // or { "vs": 2 } for a won 1v2
      "round_kills": 5,                    // the player's kills in the whole round
      "start_tick": 91456, "end_tick": 93790, "duration_s": 36.469,  // clip range, padding included
      "round_freeze_end_tick": 89263,
      "kills": [
        {
          "tick": 91648,
          "offset_s": 3.0,                 // seconds from start_tick
          "victim": { "steamid": "...", "name": "...", "team": "CT" },
          "weapon": "mac10",
          "flags": [],                     // e.g. ["headshot", "opening_kill"]
          "distance_m": 0.0,               // meters
          "attacker_pos": [x, y, z], "attacker_pitch_yaw": [pitch, yaw],
          "victim_pos": [x, y, z], "victim_pitch_yaw": [pitch, yaw]
        }
      ]
    }
  ]
}
```

Kill flags: `headshot`, `wallbang`, `through_smoke`, `noscope`, `blind` (killer flashed), `airborne` (killer in the air), `long_distance`, `knife`, `zeus`, `collateral` (extra victim of one bullet), `opening_kill`, `round_winning_kill`, `after_round_end` (exit frag: scored only with the `exit_kill` weight).

Rules (see the docstring of `src/cs2hd/highlights.py` and `config.example.toml` for the weights):
- One highlight = one player's kills in one round. Kills more than `merge_gap_seconds` apart are split, except in rounds with `keep_together_min_kills` or more kills and during a won clutch.
- A clutch is detected by replaying the round's deaths from the players alive at freeze end; it counts when the last player's team wins the round.
- Teamkills, suicides and world deaths never count.
