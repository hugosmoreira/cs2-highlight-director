# Output folder and `highlight.json` (`cs2hd.capture/1`)

`cs2hd render <demo>` writes one folder per highlight:

```
output/<demo file name>/
  cs2-console.log                       CS2's console during the last recording session (for troubleshooting)
  <highlight id>/                       e.g. r15_76561198000000000 (round 15, that player)
    highlight.json
    <id>_killer_pov.mp4                 first person on the highlight player
    <id>_victim_pov_k1.mp4              first person on the 1st victim, k2 for the 2nd, ...
    <id>_chase.mp4                      third person behind the highlight player
    <id>_victim_closeup_k1.mp4          free camera 2-4 m from the 1st victim, side-on
    <id>_reverse_k1.mp4                 free camera behind the 1st victim, looking back at the killer
    <id>_overhead.mp4                   from above, following the highlight player
    <id>_wide.mp4                       high wide shot of the whole fight
    <id>_orbit_k1.mp4                   circles the 1st victim around the kill, slow motion (not aligned)
    <id>_<free angle>.campath.xml       the camera path of each free-camera clip (HLAE campath)
    <id>_tactical_2d.mp4                2D map view, rendered from demo data
```

Free-camera angles come from recipes ([recipes.md](recipes.md)). If no usable camera spot exists for one, its fallback recipe is used and the clip carries the fallback's name; the angle that was asked for is listed in `highlight.json` with `"status": "skipped"`, the reason and, if a fallback covers it, `replaced_by`.

All clips of a highlight except orbits:
- cover the same demo ticks and have exactly the same number of frames;
- carry the same timecode (demo time of the first frame), so an editor can build a multicam clip by timecode or by first frame;
- have game audio, except the 2D view. The audio is recorded from the camera's point of view of that angle.

After the victim dies, a victim POV shows CS2's death cam for a moment and then, as CS2's spectator does, follows the killer in first person (identical to the killer POV) until the end of the clip. Cut victim POVs at the death.

## highlight.json

```jsonc
{
  "schema": "cs2hd.capture/1",
  "generator": "cs2hd 0.1.0",
  "demo": { "path": "...", "map": "de_dust2", "server": "...", "tickrate": 64, "rounds": 23 },
  "highlight": { /* the same object as in the highlights JSON, see highlights-json.md */ },
  "video": {
    "width": 1920, "height": 1080, "fps": 60, "codec": "h264", "hud": "killfeed",
    "viewmodel": true, "crosshair": false,
    "frames": 1581, "start_tick": 96539, "end_tick": 98225, "timecode": "00:25:08:25"
  },
  "angles": {
    "killer_pov": {
      "file": "r15_..._killer_pov.mp4",
      "camera": { "type": "spec_player", "spec_mode": 1, "target": { "steamid": "...", "name": "player1" }, "slot": 1 },
      "status": "done",                 // or "failed" with "error"
      "frames": 1581, "size": [1920, 1080], "audio": true,
      "updated": "2026-11-04T02:40:52+00:00"
    },
    "tactical_2d": { "file": "...", "camera": { "type": "tactical_2d" }, "status": "done", "...": "..." },
    "overhead": {
      "file": "r15_..._overhead.mp4",
      "camera": {
        "type": "free", "recipe": "overhead", "aligned": true, "slow_motion": 1,
        "start_tick": 96539, "end_tick": 98225,
        "placement": { "keys": 107, "clear_fraction": 1.0, "lowered_keys": 0, "repaired_keys": 0, "cuts": 0,
                       "max_height": 393, "min_height": 364 },
        "interpolation": "linear",        // dense path: every 8th key is listed here, all are in the .campath.xml
        "keys_format": ["tick", "x", "y", "z", "pitch", "yaw", "fov"],
        "keys": [[96539, "x", "y", "z", "pitch", "yaw", 70.0], "..."]
      },
      "status": "done", "frames": 1581, "fps": 60, "...": "..."
    },
    "orbit_k3": { "camera": { "type": "free", "recipe": "orbit", "aligned": false, "slow_motion": 4, "...": "..." },
                  "fps": 240, "...": "..." },
    "wide": { "camera": { "type": "free", "recipe": "wide" }, "status": "skipped", "reason": "wide: no usable spot ..." },
    "victim_closeup_k2": { "camera": { "type": "free", "recipe": "victim_closeup", "replaced_by": "reverse_k2" },
                           "status": "skipped", "reason": "victim_closeup: no usable spot ...; replaced by reverse_k2" }
  }
}
```

## Resume

Rerunning the same command skips every angle whose status is `done` and whose file still exists, as long as the `video` settings are unchanged and - for free cameras - the camera placement is the same (a changed recipe or new map data records that angle again). Changing a setting that alters the pictures (size, fps, codec, HUD, viewmodel, crosshair) or the highlight's tick range records everything again. `--force` redoes all.
