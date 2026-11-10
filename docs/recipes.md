# Free-camera recipes

Free-camera angles are described by TOML files. The built-in ones are in [`src/cs2hd/recipes`](../src/cs2hd/recipes); put your own in a folder and set `recipes_dir` in `config.toml`. A recipe with the same `name` as a built-in one replaces it. A recipe's name is also its angle name in `[capture] angles` and in the clip file names (`<id>_<name>.mp4`, or `<id>_<name>_k<N>.mp4` for per-kill recipes).

Check placements without starting CS2:

```
uv run cs2hd shots <demo> --rank 1                  # every recipe, with a map preview PNG
uv run cs2hd shots <demo> --rank 1 --angles orbit   # just one
```

## How placement works

1. The map's collision mesh is read from your CS2 install (Source2Viewer-CLI, once per CS2 update). Player clips, grenade clips, glass and fences are ignored because a camera sees through them.
2. Candidate positions are sampled from the recipe's `distance` x `height` x `bearing` ranges around the `anchor`.
3. A candidate is rejected if it is outside the map (no floor below), inside or within 14 units of a wall, or if a `need_visible` subject would be out of frame or hidden at the moments that matter (the kill, and half a second before it for the victim).
4. The rest are scored: `want_visible` subjects seen, subjects inside the frame, and closeness to the middle of each range. The best one wins.
5. If nothing is usable, the `fallback` recipe is tried. A fallback clip is named after the recipe that made it (an `overhead` that falls back to `wide` produces `<id>_wide.mp4`, never a wide shot called overhead), and it is recorded once even if several angles fall back to it or it is also requested directly. The angle that was asked for is listed in `highlight.json` with `"status": "skipped"`, the reasons and `replaced_by`. A fallback must have the same `per_kill` value as the recipe it replaces.

Camera paths (track and orbit shots) are smoothed (moving average + a limit on how fast the camera turns) and written as HLAE campaths with cubic interpolation. The campath of every free-camera clip is saved next to it (`<clip>.campath.xml`), so it can be loaded into HLAE by hand for the same demo.

### Track shots (overhead)

For every key the camera looks for a clear spot above and behind the player: at full height first, then lower (a low ceiling turns the top-down view into a high angle from behind, `low_pitch`), on the current side first, then swung around the player, preferring spots it can reach without crossing a wall. The smoothed path is then checked again, because smoothing can pull a camera into a wall: a bad point is moved back toward its checked position, or the camera stays where it was while its aim keeps following the player. When the next usable spot is behind a wall or too far to fly to (more than 1000 units/s), the camera **cuts** to it instead of flying through geometry. Track paths are interpolated by cs2hd itself (a smooth curve sampled every 2 ticks, each stretch between cuts on its own) and played back by HLAE with linear interpolation, because HLAE's cubic interpolation overshoots for a few frames around a cut. More than one cut per 10 seconds, or a clear view for less than `min_visible_fraction` of the path, and the shot is given up (fallback). `highlight.json` records `cuts`, `repaired_keys`, `lowered_keys` and `clear_fraction`.

## Keys

| Key | Shots | Meaning |
|---|---|---|
| `name` | all | Angle name. |
| `shot` | all | `static` (one camera position for the whole clip), `track` (follows the highlight player), `orbit` (circles the victim around the kill). |
| `per_kill` | all | `true`: one clip per kill (`_k1`, `_k2`, ...). Orbits must be per kill. |
| `anchor` | all | Where the camera is placed around: `victim`, `killer` (at the kill), or `action` (centre of the killer and all victims). |
| `aim` | static | What the camera looks at: `victim`, `killer` or `action`. |
| `aim_toward_killer` | static | 0..1, moves the aim point toward the killer by this share of the camera's distance to the subject (so the subject stays in frame however far away the killer is). |
| `distance` | static, orbit | `[min, max]` world units from the anchor (39 units = 1 m). |
| `height` | all | `[min, max]` units above the anchor's eye height (track: above the player's eye). |
| `bearing` | static | `[min, max]` degrees around the anchor, measured from the victim->killer direction (anchor victim) or killer->victim (anchor killer). 90 = side-on, 180 = behind. |
| `both_sides` | static | Also try the mirrored bearings. |
| `fov` | all | Horizontal field of view in degrees. |
| `need_visible` | static, orbit | Subjects that must be in clear sight: `victim`, `killer`, `victims` (all victims of the highlight). |
| `want_visible` | static | Subjects that raise the score when visible. |
| `min_visible_fraction` | static (not per kill), track | Share of the moments/keys at which the needed subjects must be visible (default 0.6 for static, overhead uses 0.8). |
| `fallback` | all | Recipe to try when this one finds no spot; `""` for none. |
| `pitch`, `low_pitch`, `min_height` | track | Degrees down at full height; degrees down when the ceiling forces the camera below `min_height`. |
| `key_every_ticks`, `smooth_keys`, `max_turn_per_key` | track, orbit | Camera key spacing (64 ticks = 1 s), moving-average window, and turn-rate limit in degrees per key. |
| `sweep` | orbit | Degrees travelled around the victim. |
| `window_seconds` | orbit | `[before, after]` the kill, in seconds of game time. |
| `slow_motion` | orbit | Records at `fps x slow_motion`; played at normal fps it is that many times slower. The clip covers only the window, so it does not line up frame-for-frame with the other angles (`"aligned": false`). |

Unknown keys are reported as errors, so a typo never silently does nothing.
