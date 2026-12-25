# CS2 Highlight Director (working name)

Local, open-source tool that turns CS2 match demos (`.dem`) into highlight clips filmed from several camera angles, for editing frag movies. Runs entirely on your PC.

**Status: early development.** Working: demo parsing, highlight detection and ranking (Phase 1), tactical 2D video (Phase 2), recording in CS2 from the killer's POV, each victim's POV and a chase camera (Phase 3), collision-aware free cameras: victim close-up, reverse shot, overhead, wide and slow-motion orbit (Phase 4). The local UI comes next. Research notes in [docs/RESEARCH.md](docs/RESEARCH.md), output format in [docs/output.md](docs/output.md), dependency safety in [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md).

## Quick start

Requires Python 3.11+, [uv](https://docs.astral.sh/uv/), ffmpeg on PATH, and CS2 installed (radar images and map collision are read from your own install, never bundled). Recording in CS2 also needs [HLAE](https://github.com/advancedfx/advancedfx/releases) 2.193.0 or newer (after a CS2 update you usually need the newest HLAE; `cs2hd render` says so when the installed one no longer fits); the free-camera angles also need [Source2Viewer-CLI](https://github.com/ValveResourceFormat/ValveResourceFormat/releases) (`cli-windows-x64.zip`), which reads each map's collision once per CS2 update so cameras never sit inside walls.

> **VAC:** `cs2hd render` starts CS2 through HLAE with `-insecure` (VAC disabled). Never join an online server in a CS2 session started by this tool; close it and start CS2 normally from Steam to play.

```
copy config.example.toml config.toml   # then set steamid64
uv run cs2hd demos                     # demos CS2 downloaded, newest first
uv run cs2hd players 1                 # players in demo #1 with their SteamID64
uv run cs2hd highlights 1              # ranked highlights for your SteamID64
uv run cs2hd highlights 1 --all --top 20 --json output/highlights.json
uv run cs2hd tactical 1                # 2D video of your #1 highlight -> output/<demo>/<id>/tactical_2d.mp4
uv run cs2hd tactical 1 --rank 3 --still   # one PNG frame instead (quick preview)
uv run cs2hd render 1 --dry-run        # what would be recorded for your 3 best highlights
uv run cs2hd render 1                  # record them: output/<demo>/<id>/<id>_<angle>.mp4 + highlight.json
uv run cs2hd render 1 --rank 2 5 --fps 120 --codec prores --hud none
uv run cs2hd render 1 --angles killer_pov,overhead,orbit   # only some angles
uv run cs2hd render 1 --quality small --kill-clips full     # smaller files; per-kill clips over the whole highlight
uv run cs2hd shots 1 --rank 1          # where the free cameras would go, as a map preview (no game)
```

Angles: `killer_pov`, `victim_pov` (one per victim), `chase`, `tactical_2d`, plus free cameras from [recipes](docs/recipes.md): `victim_closeup`, `reverse`, `orbit` (one per kill), `overhead`, `wide`.

Per-kill clips (victim POV, close-up, reverse) cover 3 s before to 1.5 s after their kill, not the whole highlight; their timecode puts them in the right place next to the full-length angles.

`render` resumes: rerun it after an interruption and finished clips are skipped. Recording settings live in `[capture]` in `config.toml`.

A demo can be given as a path, as its number in `cs2hd demos`, or as `latest`. The 2D video uses the same frame timing as the in-game recordings, so it lines up with them in a multicam edit.

## Tests

```
uv run pytest
```

Set `[dev] test_demo` in `config.toml` to also run the tests against a real demo.
