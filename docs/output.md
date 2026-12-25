# Output folder and `highlight.json` (`cs2hd.capture/1`)

`cs2hd render <demo>` writes one folder per highlight:

```
output/<demo file name>/
  cs2-console.log                       CS2's console during the last recording session (for troubleshooting)
  <highlight id>/                       e.g. r15_76561198000000000 (round 15, that player)
    highlight.json
    highlight.json.bak                  the version before the last change (used if highlight.json is damaged)
    <id>_killer_pov.mp4                 first person on the highlight player
    <id>_victim_pov_k1.mp4              first person on the 1st victim around the kill, k2 for the 2nd, ...
    <id>_chase.mp4                      third person behind the highlight player
    <id>_victim_closeup_k1.mp4          free camera 2-4 m from the 1st victim, side-on, around the kill
    <id>_reverse_k1.mp4                 free camera behind the 1st victim, looking back at the killer, around the kill
    <id>_overhead.mp4                   from above, following the highlight player
    <id>_wide.mp4                       high wide shot of the whole fight
    <id>_orbit_k1.mp4                   circles the 1st victim around the kill, slow motion (not aligned)
    <id>_<free angle>.campath.xml       the camera path of each free-camera clip (HLAE campath)
    <id>_tactical_2d.mp4                2D map view, rendered from demo data
```

Free-camera angles come from recipes ([recipes.md](recipes.md)). If no usable camera spot exists for one, its fallback recipe is used and the clip carries the fallback's name; the angle that was asked for is listed in `highlight.json` with `"status": "skipped"`, the reason and, if a fallback covers it, `replaced_by`.

All clips of a highlight except orbits sit on one timeline:
- **Full-length clips** (killer POV, chase, overhead, wide, 2D view) cover the same demo ticks, have exactly the same number of frames and carry the same timecode (demo time of the first frame).
- **Per-kill clips** (victim POV, victim close-up, reverse) cover only a window around their kill: `kill_window` in `[capture]`, by default 3 s before to 1.5 s after, inside the highlight. The window starts on one of the highlight's frames, so frame *n* of the clip is exactly frame `start_frame + n` of the full-length clips, and its timecode is that frame's. An editor that syncs by timecode puts it in the right place. With `kill_clips = "full"` they cover the whole highlight like the others.
- Frame *n* of a clip shows demo tick `start_tick + (n + 1) * 64 / fps`. In-game takes are recorded a little early and cut at the frame whose game time (from HLAE's camera export) is closest to that, so each clip is at most half a frame (8 ms at 60 fps) off; `sync.error_frames` in `highlight.json` says by how much. The 2D view is rendered at exactly those ticks.
- All have game audio, except the 2D view. The audio is recorded from the camera's point of view of that angle.

After the victim dies, a victim POV shows CS2's death cam. With `kill_clips = "full"` it then follows the killer in first person (identical to the killer POV) until the end of the clip, as CS2's spectator does; cut it at the death.

## highlight.json

```jsonc
{
  "schema": "cs2hd.capture/1",
  "generator": "cs2hd 0.1.0",
  "demo": { "path": "...", "map": "de_dust2", "server": "...", "tickrate": 64, "rounds": 23 },
  "highlight": { /* the same object as in the highlights JSON, see highlights-json.md */ },
  "video": {
    "width": 1920, "height": 1080, "fps": 60, "codec": "h264", "quality": "high", "hud": "killfeed",
    "viewmodel": true, "crosshair": false,
    "frames": 1581, "start_tick": 96539, "end_tick": 98225, "timecode": "00:25:08:25"
  },
  "angles": {
    "killer_pov": {
      "file": "r15_..._killer_pov.mp4",
      "camera": { "type": "spec_player", "spec_mode": 1, "target": { "steamid": "...", "name": "player1" }, "slot": 1 },
      "status": "done",                 // or "failed" with "error"
      "start_tick": 96539, "end_tick": 98225, "timecode": "00:25:08:25",
      "start_frame": 0,                 // first frame of this clip on the highlight's timeline (not for orbits)
      "frames": 1581, "size": [1920, 1080], "audio": true,
      "sync": { "skipped_frames": 15, "error_frames": 0.216 },  // where the take was cut; first frame's offset
      "updated": "2026-11-04T02:40:52+00:00"
    },
    "victim_pov_k2": { "file": "...", "camera": { "type": "spec_player", "...": "..." }, "status": "done",
                       "start_tick": 97003, "end_tick": 97291, "timecode": "00:25:16:00", "start_frame": 435,
                       "frames": 270, "...": "..." },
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

Rerunning the same command skips every angle whose status is `done` and whose file still exists, as long as the `video` settings are unchanged and - for free cameras - the camera placement is the same (a changed recipe or new map data records that angle again). A per-kill clip is also recorded again when its window changes, and an in-game clip without `sync` (recorded before clips were cut by frame times, possibly 1-3 frames off) is recorded again (`kill_window`, `kill_clips`). Changing a setting that alters the pictures (size, fps, codec, quality, HUD, viewmodel, crosshair) or the highlight's tick range records everything again. `--force` redoes all.

`highlight.json` is flushed to disk before it replaces the old one, and the old one is kept as `highlight.json.bak`. If the PC loses power mid-run and `highlight.json` comes back unreadable, the next run says so and resumes from the backup (at most the last clip is recorded again). A clip file of 0 bytes never counts as done.
