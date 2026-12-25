# Phase 0 research

Status as of **2026-11-01**. CS2 build on the dev machine: `ClientVersion=2000939`, `PatchVersion=1.41.9.4` (Oct 30 2026, from `game/csgo/steam.inf`).

Legend:
- **CONFIRMED (local)** - tested on the dev machine.
- **CONFIRMED (source)** - seen in official docs, source code, release notes or a game dump (link given). Entries marked **✓** were re-read directly from the primary source during this review because the capture design depends on them; the others were collected by research passes over the linked pages.
- **UNVERIFIED** - inferred, forum/hearsay, or CS:GO-era information not yet checked on CS2. What is still open after the spike is listed at the end of [§10](#10-spike-results-2026-11-01).

Sections 2-9 are the desk research. The in-game spike results are in [§10](#10-spike-results-2026-11-01) and override anything earlier where they differ.

---

## 1. Local environment (dev machine)

| Item | Finding | Status |
|---|---|---|
| CS2 install | `C:\Program Files (x86)\Steam\steamapps\common\Counter-Strike Global Offensive\game\bin\win64\cs2.exe`. Steam path from registry `HKCU\Software\Valve\Steam\SteamPath`, library list in `steamapps\libraryfolders.vdf` (app `730`). | CONFIRMED (local) |
| Downloaded match demos | `<CS2>\game\csgo\replays\match730_<matchid>_<id>_<id>.dem`, plain uncompressed `.dem` (`PBDEMS2` magic), each with a `.dem.info` sidecar (~3.5-7 KB, protobuf match info, format UNVERIFIED). Some `.dem.info` files have no `.dem` next to them (demo deleted/expired) - the browser must handle that. | CONFIRMED (local) |
| Other demos | Users also keep demos directly in `<CS2>\game\csgo\` (renamed downloads). The folder browser should scan both. | CONFIRMED (local) |
| Python | 3.12.10 (system); uv 0.12.19 also manages 3.13/3.14. | CONFIRMED (local) |
| ffmpeg | 8.1.2 (gyan.dev full build, winget) on PATH. | CONFIRMED (local) |
| OBS Studio | Installed (`C:\Program Files\obs-studio\bin\64bit\obs64.exe`). | CONFIRMED (local) |
| HLAE | Not installed system-wide. For the spike, 2.192.10 was extracted to `%LOCALAPPDATA%\cs2-highlight-director\hlae\2.192.10\`. | CONFIRMED (local) |
| `gameinfo.gi` | Stock; no Metamod/addon entries; `csgo\addons` does not exist. | CONFIRMED (local) |

## 2. Demo parsing

### demoparser2 (LaihoE/demoparser) - recommended for Phase 1

- Latest **0.42.1** (2026-10-25), MIT, `requires_python >=3.8`, Windows wheels cp38-cp314. [PyPI](https://pypi.org/project/demoparser2/#history) - CONFIRMED (source)
- Breakages after CS2 updates happen but have been fixed fast (e.g. [#320](https://github.com/LaihoE/demoparser/issues/320) animgraph update -> fixed and released the same day, 2026-04-21). Open issues mostly concern FACEIT `.zst` demos, bots, deathmatch. Valve MM demos parse fine. - CONFIRMED (source)

**Local test:** `demoparser2 0.42.1` parsed a demo recorded **today** on the current build (`game_directory=/opt/srcds/cs2/csgo_v2000939/csgo`, `patch_version=14194`, `de_dust2`, 20 rounds, 153 `player_death` rows) in **4.4 s**. - CONFIRMED (local)

`parse_event("player_death", player=[...], other=["total_rounds_played"])` columns, exactly as returned:

```
assistedflash, assister_{X,Y,Z,name,pitch,steamid,team_num,yaw}, attacker_{X,Y,Z,name,pitch,steamid,team_num,yaw},
attackerblind, attackerinair, distance, dmg_armor, dmg_health, dominated, headshot, hitgroup, noreplay, noscope,
penetrated, revenge, thrusmoke, tick, total_rounds_played, user_{X,Y,Z,name,pitch,steamid,team_num,yaw},
weapon, weapon_fauxitemid, weapon_itemid, weapon_originalowner_xuid, wipe
```

Every "special kill" in the spec maps to a native field: headshot (`headshot`), wallbang (`penetrated` > 0), through smoke (`thrusmoke`), noscope (`noscope`), while blind (`attackerblind`), airborne (`attackerinair`), long distance (`distance`), knife/zeus (`weapon`). Collateral = 2+ deaths with the same attacker, tick and weapon (derived). Killer/victim position and view angles at the kill tick come for free.

- `distance` is in **meters**: first kill of the test demo has attacker->victim delta ≈ (116, 983, 17) units ≈ 990 units × 0.0254 = 25.1 m, and `distance=25.07`. - CONFIRMED (local)
- Events present in a current Valve MM demo (`list_game_events()`): `round_end` (`reason, round, tick, winner`), `round_freeze_end`, `round_officially_ended`, `round_prestart/poststart`, `begin_new_match`, `player_hurt`, `player_blind`, `weapon_fire`, `bullet_damage`, `player_bullet_hit`, grenade `*_detonate` / `inferno_*` / `smokegrenade_expired`, bomb events, `player_spawn`, `player_team`, `item_equip`. - CONFIRMED (local)
- `parse_ticks(["X","Y","Z","pitch","yaw","is_alive","team_num","health"], ticks=[...])` returns per-player rows with `steamid` and `name`. More props exist: `active_weapon_name`, `flash_duration`, `is_airborne`, `velocity`, `is_warmup_period`, `is_freeze_period`. - CONFIRMED (local) / ([maps.rs](https://raw.githubusercontent.com/LaihoE/demoparser/main/src/parser/src/maps.rs), source)
- Tick rate: Valve MM demos are 64 tick; compute it as `playback_ticks / playback_time` rather than assuming. - CONFIRMED (source, [awpy docs](https://awpy.readthedocs.io/en/latest/reference.html))

Notes for Phase 1: filter warmup kills (round 0 kills exist in the test demo); ignore players with `team_num` 0/1 (a spectator/coach shows up in tick data).

### awpy (pnxenopoulos/awpy)

- Latest **3.1.1** (2026-10-21), MIT, Python >=3.11, deps `polars>=2,<3`, `typer` (+ `matplotlib` extra). **3.x no longer depends on demoparser2**; it has its own Rust parser. ✓ [PyPI JSON](https://pypi.org/pypi/awpy/json), [repo](https://github.com/pnxenopoulos/awpy) - CONFIRMED (source)
- Outputs Polars DataFrames: `rounds`, `kills` (incl. `is_trade`), `damages`, `blinds`, `grenades`, `ticks(props)`. [datasets](https://awpy.readthedocs.io/en/latest/datasets.html) - CONFIRMED (source)
- Since 3.0 is two weeks old, we use demoparser2 (proven locally, smaller) for parsing and consider awpy only for map data/visibility (below).

## 3. Map data: collision geometry, radar images, coordinate transforms

Rule from the spec: never bundle Valve assets. Two ways to get them at runtime:

**A. awpy-data download (online, one-time).** `awpy get [version]` downloads from GitHub Releases of [pnxenopoulos/awpy-data](https://github.com/pnxenopoulos/awpy-data/releases) into `~/.awpy/<version>/` (`AWPY_DATA_DIR` overrides). Each release has radar PNGs, `.nav`, `.mesh` (awpy's own triangle format) and `map_data.json` (`pos_x, pos_y, scale, rotate, zoom, verticalsections`). Rebuilt by CI when the Steam build changes; release `2000939` (2026-10-31) covers 24 maps, matching the dev machine's build. Works offline once cached. Downloads are not checksum-verified. `VisibilityChecker(map).is_visible(a, b)` does line-of-sight against static geometry. [visibility docs](https://awpy.readthedocs.io/en/latest/visibility.html), [cli](https://awpy.readthedocs.io/en/latest/cli.html) - CONFIRMED (source)

**B. Extract from the user's own CS2 install (offline).** awpy-data's own pipeline (`scripts/pipeline.py --cs2-dir <CS2>`) runs [Source2Viewer-CLI](https://s2v.app/ValveResourceFormat/guides/command-line.html) (ValveResourceFormat, MIT, v20.1 supports the current CS2) on `maps/<map>.vpk` -> `world_physics.vmdl_c` -> glTF, then drops non-blocking surfaces (player clips, glass) and simplifies. - CONFIRMED (source, [lib.py](https://raw.githubusercontent.com/pnxenopoulos/awpy-data/main/scripts/lib.py))

Read-only check of the dev machine's VPK directories (nothing extracted): - CONFIRMED (local)
- `maps/de_mirage.vpk` contains `maps/de_mirage/world_physics.vmdl_c` and `maps/de_mirage.nav`.
- `pak01_dir.vpk` contains `panorama/images/overheadmaps/<map>_radar_psd.vtex_c` (plus `_lower_` for multi-level maps) and `resource/overviews/<map>.txt` - plain KeyValues with the radar transform (e.g. de_mirage `pos_x -3230`, `pos_y 1713`, `scale 5.00`). The overview text is readable with pure Python; textures and physics need Source2Viewer-CLI or our own decoder.

Proposal (decide in Phase 2/4, not now): default to **B** (offline, matches "no online service"), offer **A** as a convenience.

## 4. HLAE (advancedfx) on CS2

| Topic | Finding | Status |
|---|---|---|
| Version | **2.192.10** (2026-10-24), ships AfxHookSource2 0.41.9. Assets: `hlae_2_192_10.zip` (9.0 MB), `HLAE_Setup.exe` (8.2 MB), each with a `.asc` signature. [releases](https://github.com/advancedfx/advancedfx/releases) | ✓ CONFIRMED (source) |
| Update cadence | CS2 updates do break it, and fixes ship same/next day (e.g. 2026-09-23 update: [#1212](https://github.com/advancedfx/advancedfx/issues/1212) opened and fixed in 2.192.3 the same day). Old HLAE builds for old CS2 builds are listed on [a wiki page](https://github.com/advancedfx/advancedfx/wiki/Old-HLAE-versions-for-specific-CS2-versions). | CONFIRMED (source) |
| Scripted launch | `HLAE.exe -noGui -noConfig -autoStart -customLoader -hookDllPath <HLAE>\x64\AfxHookSource2.dll -programPath <cs2.exe> -cmdLine "<cs2 args>" -addEnv KEY=VALUE`. There is no CLI flag for the GUI "Launch CS2" dialog; `-customLoader` is the scripted route. [Program.cs](https://raw.githubusercontent.com/advancedfx/advancedfx/main/hlae/Program.cs) | ✓ CONFIRMED (source) |
| CS2 args for HLAE | Wiki custom-loader example: `-steam -insecure +sv_lan 1 -console -sw -w 1920 -h 1080 -afxDisableSteamStorage`. `-afxDisableSteamStorage` stops Steam Cloud from overwriting the user's normal config. Env `USRLOCALCSGO=<folder>` gives a separate config folder (added to search paths since 2.187.0). [wiki](https://github.com/advancedfx/advancedfx/wiki/AfxHookSource2) | ✓ CONFIRMED (source) |
| Recording | `mirv_streams record screen enabled 1`, `record name "<dir>"`, `record fps <n>`, `record start` / `record end`. ffmpeg presets (`afxFfmpeg`, `afxFfmpegProres`, `afxFfmpegLosslessBest`, ...) or custom: `mirv_streams settings add ffmpeg <name> "<args> {QUOTE}{AFX_STREAM_PATH}\\video.mov{QUOTE}"`. [wiki](https://github.com/advancedfx/advancedfx/wiki/Source2:mirv_streams) | ✓ CONFIRMED (source) |
| Audio | `mirv_streams record startMovieWav 1` (default on): audio via the engine's startmovie WAV into the take folder; mux afterwards. | ✓ CONFIRMED (source) |
| Fixed fps | Recording sets `host_framerate` for the duration (classic fixed timestep), so capture speed is independent of real-time performance. The wiki does **not** promise frame-perfect output, and nobody has published a measurement. | CONFIRMED (source, [RenderSystemDX11Hooks.cpp](https://raw.githubusercontent.com/advancedfx/advancedfx/main/AfxHookSource2/RenderSystemDX11Hooks.cpp)) / frame-exactness UNVERIFIED |
| ffmpeg | HLAE looks for `ffmpeg\bin\ffmpeg.exe` in its own folder (installer adds it). CS Demo Manager instead writes `<HLAE>\ffmpeg\ffmpeg.ini` with `[Ffmpeg]` `Path=<ffmpeg.exe>` to reuse an existing ffmpeg. | wiki ✓ / ini CONFIRMED (source, CSDM) |
| Free camera | `mirv_input camera`, `mirv_input position <x> <y> <z>`, `mirv_input angles <a> <b> <c>`, `mirv_input fov <f>`, `mirv_input end`, `cfg smooth ...`. **The `angles` argument order is ambiguous**: help text says `<yPitch> <xRoll> <zYaw>`, code applies it as pitch, yaw, roll. Code applies the override even outside camera mode. [MirvInput.cpp](https://raw.githubusercontent.com/advancedfx/advancedfx/main/shared/MirvInput.cpp) | ✓ CONFIRMED (source) / behaviour UNVERIFIED |
| Camera paths | `mirv_campath add / enabled 1 / load <f> / save <f> / edit interp position cubic / edit interp rotation sCubic / edit start / edit duration`. XML: `<campath><points><p t= x= y= z= fov= rx= ry= rz=/>...`. Time base of `t` (demo vs client time) not documented. [wiki](https://github.com/advancedfx/advancedfx/wiki/Source:mirv_campath) | CONFIRMED (source) / `t` UNVERIFIED |
| Tick scheduling | `mirv_cmd addAtTick <tick> "<cmds>"`, `add` (demo time), `load`/`save` XML (`<commandSystem><commands><c tick="96">cmd</c>...`), `clear`. Lets the game run commands at exact ticks instead of relying on network timing. [wiki](https://github.com/advancedfx/advancedfx/wiki/Source:mirv_cmd) | CONFIRMED (source) |
| Killfeed | `mirv_deathmsg filter add attackerMatch=x<steamid> block=0`, `lifetime`, `localPlayer` - killfeed restricted to the chosen player. | CONFIRMED (source) |
| Scripting | `mirv-script`: JavaScript (Boa) inside the game with `mirv.exec`, `getDemoTick`, game events, camera override (`events.cViewRenderSetupView`), and a **WebSocket client** (`mirv.connect_async`). Future option for tighter two-way control. [mirv-script](https://github.com/advancedfx/advancedfx/tree/main/misc/mirv-script) | CONFIRMED (source) |
| Known open bugs | [#1235](https://github.com/advancedfx/advancedfx/issues) AWP scope overlay leaks into HUD/killfeed capture; #1240 `record fps default`. | CONFIRMED (source) |
| VAC | Wiki: "Don't join any VAC protected servers, that might get you VAC banned." | ✓ CONFIRMED (source) |

## 5. CS2 console commands (demo playback, camera, clean video)

Sources: SteamDB's dump of CS2 convars/commands ([GameTracking-CS2](https://github.com/SteamDatabase/GameTracking-CS2/tree/master/DumpSource2), build 2000938, 2026-10-28) and the source of CS Demo Manager, which sends these commands to the current game. "Exists" ≠ "tested".

| Command | Notes | Status |
|---|---|---|
| `playdemo <path>` / `+playdemo` | CSDM passes an absolute path on the command line. CSDM docs: path must be Basic-Latin characters only. | CONFIRMED (source) |
| `demo_gototick <tick>` | Engine help also mentions `25%` / `42min` forms, and logs `relative=` / `pause=` flags. CSDM only sends `demo_gototick <tick>`. First ticks after `demo_gototick 0` can be skipped (CSDM clamps to ≥ 96). | exists CONFIRMED / flags UNVERIFIED |
| `demo_pause`, `demo_resume`, `demo_togglepause`, `demo_timescale`, `demo_info`, `demoui` | `demo_listhighlights` / `demo_listimportantticks` do not exist. | CONFIRMED (source) |
| `spec_player <name\|slot>` | CSDM sends `spec_mode 1` then `spec_player <slot>`; order matters; ignored if on the same tick as `demo_gototick` (since an Oct-2025 update). Slot mapping from demo data UNVERIFIED. | CONFIRMED (source) |
| `spec_mode <n>` | `1` = first person (CSDM). Chase/roaming numbers conflict between sources. | 1 CONFIRMED / rest UNVERIFIED |
| `spec_goto x y z pitch yaw` | 5 args, no roll. **Since the 2026-10-14 update the demo free camera ignores `spec_goto` unless `cl_demo_freecam 0` is set first**; leave with `spec_mode 1; cl_demo_freecam 1`. So exact camera placement works without HLAE. ✓ [playback_cameras.cpp](https://raw.githubusercontent.com/akiver/cs-demo-manager/main/cs2-server-plugin/cs2-server-plugin/playback_cameras.cpp) | ✓ CONFIRMED (source) |
| `spec_player_by_accountid` | CS:GO only. | not in CS2 |
| HUD | `cl_drawhud 0` (cheat -> `sv_cheats 1`, allowed in demos), `cl_draw_only_deathnotices 1`, `cl_drawhud_force_deathnotices/radar/teamid_overhead -1`. | CONFIRMED (source) |
| Viewmodel / crosshair | `r_drawviewmodel 0` (cheat), `viewmodel_fov`, `viewmodel_offset_x/y/z`, `crosshair 0`, `cl_crosshair*`. | CONFIRMED (source) |
| Names / x-ray | `cl_teamid_overhead_mode 0-3`, `spec_show_xray 0`. | CONFIRMED (source) |
| Clutter | `cl_hud_telemetry_*_show 0`, `cl_trueview_show_status 0`, `r_show_build_info 0`, `cl_showfps 0`, `cl_hide_avatar_images`, `safezonex/y`. | CONFIRMED (source) |
| Voice / sound | `tv_listen_voice_indices -1\|0` (+ `_h`), `volume`, `snd_*_volume`. `voice_enable` does not exist. | CONFIRMED (source) |
| Time | `host_timescale` (cheat), `host_framerate`, `demo_timescale`. `engine_no_focus_sleep 0` keeps full speed when unfocused. | CONFIRMED (source) |
| `startmovie` / `endmovie` | Still present (TGA + WAV), developer-flagged; CSDM uses it without HLAE. | CONFIRMED (source) |

## 6. Remote control of a running CS2

| Option | Finding | Status |
|---|---|---|
| `-netconport <port>` (TCP console) | **Broken on Windows CS2 since 2024**: the socket is created before `WSAStartup`, so it fails. [Valve issue #3603](https://github.com/ValveSoftware/csgo-osx-linux/issues/3603) still open (last confirmations Dec 2025, Sep 2026). Workarounds: launch with `-tools`, or HLAE's **`-afxFixNetCon`**, which just calls `WSAStartup` early ([AfxHookSource2/main.cpp](https://raw.githubusercontent.com/advancedfx/advancedfx/main/AfxHookSource2/main.cpp)). | ✓ CONFIRMED (source) |
| netcon + HLAE in practice | [noih/cs-demodesk](https://github.com/noih/cs-demodesk) launches `-insecure -novid -windowed -width 1920 -height 1080 -netconport {port} -afxFixNetCon -afxDisableSteamStorage +engine_no_focus_sleep 0` via HLAE `-customLoader`, connects plain TCP to 127.0.0.1 (no password), sends LF-terminated commands and reads console output on the same socket (syncs with `echo <marker>`). | ✓ CONFIRMED (source) |
| VConsole2 (port 29000) | Works with `-tools` ([CS2RemoteConsole](https://github.com/theokyr/CS2RemoteConsole)); without `-tools` UNVERIFIED. | CONFIRMED (source) |
| `-concommandpipe` | Engine string "-concommandpipe requires -insecure" exists; undocumented. | UNVERIFIED |
| CSDM plugin | Copies its own `server.dll` proxy into `game\csgo\csdm\bin\`, temporarily edits `gameinfo.gi`, talks over WebSocket, runs `<demo>.dem.json` tick->command actions. Works, but modifies game files and has an open hang since the 2026-08-19 update ([#1458](https://github.com/akiver/cs-demo-manager/issues/1458)). | CONFIRMED (source) |
| Game State Integration | Read-only HTTP push; behaviour during demo playback UNVERIFIED. | - |

## 7. OBS fallback

- obs-websocket v5 is built into OBS 28+ (default port 4455). Requests: `StartRecord`, `StopRecord` (returns `outputPath`), `GetRecordStatus`, `SetRecordDirectory` (v5.3+), `SetProfileParameter`. [protocol.md](https://github.com/obsproject/obs-websocket/blob/master/docs/generated/protocol.md) - CONFIRMED (source)
- Python client: **obsws-python 1.8.1** (2026-10-31, maintained). simpleobsws has had no release since 2025-06. - CONFIRMED (source)
- OBS's own compatibility list: CS2 Game Capture "may require the `-allow_third_party_software` launch option" ([compatibility.json](https://github.com/obsproject/obs-studio/blob/master/plugins/win-capture/data/compatibility.json)); some users still get black screens and fall back to Window Capture. - CONFIRMED (source) / reliability UNVERIFIED
- Real-time only: frame drops possible, no slow-motion at high fps beyond what the PC renders live.

## 8. Prior art

| Project | How it drives CS2 | License | Use for us |
|---|---|---|---|
| [CS Demo Manager](https://github.com/akiver/cs-demo-manager) (v3.20.1) | HLAE + own `server.dll` plugin + WebSocket; tick->command JSON; `mirv_streams` -> ffmpeg; WAV muxed after; fixed map cameras via `spec_goto`. No camera paths. | MIT | Reference for exact command sequences and CS2 quirks. |
| [noih/cs-demodesk](https://github.com/noih/cs-demodesk) | HLAE `-customLoader` + netcon (`-afxFixNetCon`) + `mirv_cmd` XML schedule + `echo` markers. Touches no game files. | **AGPL-3.0** | Architecture idea only - **do not copy code** into an MIT project. |
| Rovniy/cs2-highlights-maker, thouravi/clippr, saidazimisroil/cs2-highlighter | HLAE (some reuse CSDM's plugin or CLI). | various | Confirms HLAE is the community standard. |
| Keanoski/CS2-Highlight-Automator-for-OBS | obs-websocket, real-time. WIP. | - | OBS route reference. |

## 9. Recommendation (validated by the spike in §10; stack still needs your approval)

**Capture: HLAE + netcon, driven from Python.**
1. Launch `HLAE.exe -noGui -noConfig -autoStart -customLoader -hookDllPath ...\x64\AfxHookSource2.dll -programPath ...\cs2.exe -cmdLine "-steam -insecure -novid -sw -width W -height H -netconport <free port> -afxFixNetCon -afxDisableSteamStorage +engine_no_focus_sleep 0 +playdemo <demo>" -addEnv USRLOCALCSGO=<tool's own config folder>`.
2. Python connects to `127.0.0.1:<port>` and talks to the console (send commands, read output, sync with `echo` markers).
3. Tick-exact timing: load a `mirv_cmd` XML schedule (record start/stop, camera changes at exact ticks), so the game, not Python's network timing, decides when things happen.
4. Record with `mirv_streams` at a fixed fps straight to an ffmpeg pipe; WAV audio muxed afterwards.
5. Cameras: `spec_mode`/`spec_player` for POVs; `mirv_input` / `mirv_campath` for free cameras and smooth paths; vanilla `cl_demo_freecam 0; spec_goto ...` as a fallback.

Why: frame-rate-independent capture (needed for 120/240 fps slow motion), no game files modified (unlike the CSDM plugin), the most widely used tool in the community, fast fixes after CS2 updates. Costs: users must install HLAE; every CS2 update can break it for about a day; VAC safety rules apply (`-insecure`, never join online servers in that session - `-insecure` itself only blocks secure servers, per community reports; HLAE's own warning is above).

**Fallback:** OBS + obs-websocket (real-time) only if HLAE is unavailable or broken after an update.

**Parsing:** demoparser2. **Map data:** decide in Phase 2/4 (§3).

## 10. Spike results (2026-11-01)

Script: [`spike/capture_spike.py`](../spike/capture_spike.py) (`uv run spike/capture_spike.py --hlae <HLAE.exe> --demo <file.dem>`). HLAE 2.192.10 from the official GitHub release (SHA-256 checked against the release digest), CS2 build 2000939, demo `match730_<id>.dem` (de_dust2, today). Moment: first kill of the match, tick 12225 (a Glock headshot), takes cover ticks 12033-12352 (kill at 3.0 s), 1280×720, 60 fps, H.264 via HLAE -> ffmpeg.

Four runs. Runs 1-2 failed on my own mistakes (see "lessons"), runs 3-4 recorded all three takes. Final run: everything below is **CONFIRMED (local)** unless stated.

| # | Question | Result |
|---|---|---|
| 1 | netcon + `-afxFixNetCon` works | Yes. Port accepted a connection 3 s after launch; console output streams back over the socket. |
| 2 | HLAE 2.192.10 hooks build 2000939 | Yes. Console banner `AfxHookSource2 (Oct 24 2026 17:18:23)`; `mirv_*` commands answer. |
| 3 | When is the demo ready? | Wait for the engine line `CL:  Signon traffic "DEMO"` (3 s after `playdemo` here). **`mirv_cmd` rejects entries before that** (`Error - Not currently playing back a demo.`). `demo_info` prints the header (`server_start_tick`, `playback_ticks`) but not the current tick. |
| 4 | Spectate a given player in first person | `spec_mode 1` then `spec_player <slot>`, slot = demoparser2 `parse_ticks(["user_id"])` + 1. Correct player confirmed in the frame. Chase/roaming `spec_mode` values still untested. |
| 5 | `mirv_input angles` order | **pitch, yaw, roll** (as the code does; the help text is wrong). |
| 6 | Free camera at exact position/angle | Both work and frame the victim as computed: vanilla `cl_demo_freecam 0` + `spec_goto x y z pitch yaw`, and HLAE `mirv_input camera` + `position` + `angles` (overrides the view even while the spectator is in first person). The two differ slightly in framing (different FOV convention) - set FOV explicitly in Phase 4. |
| 7 | Frame-exact fixed-fps recording, audio sync | Yes. Frames advance exactly 64/60 ticks each; the in-game tick counter read at frames 0, 1, 2, 3, 150, 299, 300 is **identical in all three takes**, so angles line up frame-for-frame for multicam. Frame count: the frame on which `record end` runs is still captured, so `record end` at `start + N_ticks - 1` gives exactly `N_ticks × fps / 64` frames (300). WAV is 44.1 kHz stereo 16-bit, 4.992 s vs 5.000 s video (pad audio when muxing). |
| 8 | Tick numbering | **demoparser2 ticks = `mirv_cmd addAtTick` ticks = in-game tick counter** (kill at the expected frame). The console's "game tick" is offset by `server_start_tick` (4234) - not used. |
| 9 | HLAE with the system ffmpeg | `<HLAE>\ffmpeg\ffmpeg.ini` with `[Ffmpeg] Path=<ffmpeg.exe>` works with ffmpeg 8.1.2. Preset `-c:v libx264 -preset veryfast -crf 18 -pix_fmt yuv420p {QUOTE}{AFX_STREAM_PATH}\\video.mp4{QUOTE}` -> `<record name>\take0000\video.mp4` + `audio.wav`. |
| 10 | Clean video cvars | `cl_drawhud 0` (after `sv_cheats 1`) hides the whole HUD; `cl_draw_only_deathnotices 1` = killfeed only; **`demo_ui_mode 0` (set before `playdemo`) hides the new demo playback bar**, which otherwise is recorded. Not yet checked visually: crosshair toggle (a small crosshair dot is still visible in the killfeed-only POV), `r_drawviewmodel 0`, overhead names. |
| 11 | Scripted launch | `HLAE.exe -noGui -noConfig -autoStart -customLoader ... -cmdLine "-steam -insecure ..."` with the Steam env vars from `LaunchCs2.cs` works while Steam is running. |
| - | Separate config | `USRLOCALCSGO=%LOCALAPPDATA%\cs2-highlight-director\cs2cfg`: CS2 wrote all its `cs2_*_convars*.vcfg` there, so recording cvars never touch the user's real config. |
| - | Paths with spaces | Demo path and output path with spaces both work (quoted). Non-ASCII paths untested. |

Lessons from the failed runs:
- CS2's `echo` prints its arguments verbatim, quotes included; netcon does not echo commands back. Use plain marker tokens.
- `mirv_cmd` entries must not contain quotes (they are themselves quoted), so commands with quoted paths (`mirv_streams record name "..."`) are sent directly, not scheduled.

## 11. Phase 3 experiment (2026-11-03)

One CS2 session (build 2000939, HLAE 2.192.10), ten 1.5 s takes around the first kill of a real highlight, recorded through `src/cs2hd/game.py`. All **CONFIRMED (local)**:

| Question | Result |
|---|---|
| `spec_mode` values (each followed by `spec_player <slot>`) | 1, 2 and 5: first person. **3 and 4: third person behind the player**, following them (slightly different framing). Chase angle uses 3. |
| Hide the weapon | `r_drawviewmodel 0` (with `sv_cheats 1`) works. |
| Hide the crosshair | `crosshair 0` works. `cl_show_observer_crosshair 0` does not hide it: it swaps the observed player's crosshair for the local config's. |
| Volume vs recording | The recorded WAV follows `volume` linearly (RMS 523 at 0.1, 5240 at 1.0), so recordings need `volume 1`. Whether muting CS2 in the Windows volume mixer keeps the recording intact is UNVERIFIED. |
| Victim POV after the victim dies | CS2 shows its death cam briefly, then follows the killer in first person. In the first full batch the dead victims' clips were pixel-identical to the killer POV at the same frame numbers - which also proves separately recorded takes line up frame-for-frame. |
| 2560×1440 window on a 1920×1080 primary monitor | **Recorded at 1920×1080**: CS2 shrinks the window to the primary display. Higher resolutions need a bigger primary display (or fullscreen/DSR - untested). The pipeline checks the recorded size. |
| Frame count with `record end` at end-1 | 90/90 in most takes but 89/90 in two, and 179/180 at 120 fps: not reliable. The pipeline records a few ticks long and cuts to the exact count without re-encoding (`-frames:v N`, frame-exact because H.264/H.265 use `-bf 0`). Checked offline at 60/120/240 fps. |
| Timecode | `-timecode` is accepted at 60/120/240 fps in MP4 and MOV, so angles can be synced by timecode as well. |
| Speed | ~6 s wall time per 1.5 s take at 1080p60 (seek + 1 s pre-roll dominate); recording itself ~1.3× real time. |
| Paths | `mirv_streams record name` is resolved relative to `game\bin\win64` - always pass absolute paths (a relative path wrote into the CS2 install; moved out and removed). |
| Config isolation | Archived cvars (volume, crosshair, ...) persist in the sandboxed `USRLOCALCSGO` config between sessions, so every session sets them explicitly. |

## 12. Phase 4: free cameras (2026-11-04)

**Map collision.** Source2Viewer-CLI 20.1 (`cli-windows-x64.zip`, MIT, SHA-256 checked against the GitHub release digest; no network code in its CLI source) exports `maps/<map>/world_physics.vmdl_c` from the user's `maps/<map>.vpk` to GLB in **1.7 s** (de_dust2). The GLB holds 435k triangles in one mesh per collision group (`physics_group_concrete`, `physics_npcclip_playerclip`, `physics_csgo_grenadeclip`, `physics_passbullets_*`, `physics_sky`, ...). Vertex data is in Source coordinates; nodes only add a Z-up->Y-up, inches->metres matrix. Clips, glass, chain-link and pass-bullets groups are dropped as see-through (417,652 triangles left). Checked against a real demo: all 372 player positions at kill ticks have a floor 0.8 units (median) below their feet; killer eye -> victim chest is clear for 90% of kills without wallbang/smoke (the rest: crouching/partial cover with the assumed standing eye height); 2 of 3 wallbang kills are blocked. ~0.2 ms per ray with the numpy grid. **CONFIRMED (local)**

**HLAE camera paths** (`mirv_campath`), **CONFIRMED (local)** unless noted:

| Question | Result |
|---|---|
| Time base of key `t` | The demo's **game time**: `(demo tick + offset) / 64`. CS2 prints the offset on every seek: `skipping to demo tick 96411 (game tick 99173)` -> 2762 for this demo (`mirv_campath print` agrees: tick 96540 = game time 1551.596). The pipeline reads it from the seek message each session. |
| Angles in the XML | `rx` roll, `ry` pitch, `rz` yaw (CONFIRMED source: shared/CamPath.cpp; saved files agree). |
| Too few keys | A 2-key cubic path and a path whose keys share one time are refused: `Campath enabled but can not be evaluated yet. Did you add enough points?` Paths are written with at least 4 keys at distinct times. Exact minimum per interpolation UNVERIFIED. |
| Outside the keys | No extrapolation; `hold` keeps the first/last pose. Always set. |
| Recording a path | A 13-key cubic path and a 49-key orbit played smoothly while recording at fixed fps; HUD/viewmodel off as scheduled. |
| `demo_timescale 0.25` while recording | **No effect** (181 frames instead of ~720): with HLAE's fixed-fps recording the timescale is ignored. Slow motion = record at a higher fps (an orbit at 240 fps gave exactly 720 frames for 3 s). |
| Unchecked camera positions | Clip into buildings (black void, floating window frames) - why every camera position is collision-checked. |
| Linear campaths | `positionInterp="linear" rotationInterp="sLinear" fovInterp="linear"` with ~1,300 keys (one every 2 ticks) loads and plays smoothly. |
| A cut inside a campath | With HLAE's cubic interpolation, two keys one tick apart at different places gave 2 glitch frames (overshoot into a wall). With cs2hd's own dense curve + linear playback and the old pose held until 0.05 ticks before the new one, the cut is clean: the frame before shows the old view, the next frame the new one. |

**Placement audit (2026-11-09)**, 24 highlights (12 de_dust2, 12 de_nuke, 71 kills), all **CONFIRMED (local)** by raycasting the final camera paths:

| Angle | Result |
|---|---|
| victim_closeup | 69 of 71 own spot, 2 covered by the reverse shot |
| orbit | 63 of 71; 8 skipped on Nuke (no clear circle around the victim) |
| reverse | 60 of 71; 11 skipped (no spot behind the victim with a view of the killer) |
| wide | 21 of 24; 3 skipped |
| overhead | 23 of 24 (was 11 of 24 before the fixes); 35 cuts in total; 1 given up (2 cuts needed in 8 s) |

Overhead paths before the fixes: 3% (Dust2) to 11% (Nuke) of path points were inside or touching geometry, because the path was smoothed after it was checked. After: no path segment crosses geometry; 0.1% (Dust2) and 0.6% (Nuke) of the sampled points pass within 6 units of something (a possible one- or two-frame graze, e.g. a lamp post), and about 1% have no line of sight to the player (mostly the instant before a cut). Known weak spots: a camera above the rooftops can see unrendered areas outside the map (black), which the collision mesh cannot detect; the wide shot of a play that spans a large area ends up so far away that the players are tiny.

Still open (later phases): slow motion via high `record fps` + `demo_timescale` (Phase 3), recording speed at 1080p/1440p/4K (Phase 3), campath `t` time base (Phase 4), whether `mirv_input` keeps the audio listener at the spectated player (the free-cam audio matched the POV audio within 1 ms, suggesting yes - Phase 4), crosshair/viewmodel/name cvars (Phase 3), OBS fallback (only if needed), `.dem.info` format (Phase 5).

## 13. Frame alignment between takes (2026-11-11)

Found while adding per-kill clip windows: takes recorded in different CS2 sessions did not line up. All findings **CONFIRMED (local)** on the round-15 4K of the dust2 test demo, 1080p60, unless noted.

**The problem.** Each take was cut at "the first recorded frame shows demo tick `start` + 1 frame". That was only true on average:

- Clips from earlier sessions agreed with each other within 0.1 frame (audio cross-correlation against the killer POV), but every clip of one later session was 0.75-1.3 frames late, including one that started on exactly the same tick as its older version (pixel comparison: frame *m* of the new clip = frame *m + 1* of the old one).
- In a two-session experiment, the same killer-POV window recorded the old way was 2 frames off a reference, and 3 frames off the Phase 3 recording. Making the pre-roll run at the recording's fixed frame step (`host_framerate` before the seek, seek tick chosen so `record start` falls between two frames) made 3 of 4 takes agree but not the fourth, and still did not match older recordings.

**Why** (CONFIRMED source, [AfxHookSource2/RenderSystemDX11Hooks.cpp](https://github.com/advancedfx/advancedfx/blob/main/AfxHookSource2/RenderSystemDX11Hooks.cpp), `CAfxStreams::RecordStart`): HLAE switches to a fixed frame step (`host_framerate`) only when `record start` runs. Until then the demo plays in real time, and the command scheduled for a tick runs a few frames after that tick is reached. How much game time that is depends on CS2's frame rate in that session, so the first recorded frame lands a varying 1-3 frames late.

**The fix.** HLAE's camera export (`mirv_streams record cam enabled 1`) writes one line per recorded frame into the take folder (`cam_main.cam`), starting with the frame's game time (`curTime`, the same time base as campaths; CONFIRMED source, [AfxHookSource2/main.cpp](https://github.com/advancedfx/advancedfx/blob/main/AfxHookSource2/main.cpp) and [shared/CamIO.cpp](https://github.com/advancedfx/advancedfx/blob/main/shared/CamIO.cpp)). cs2hd now:

1. starts recording 16 ticks (15 frames at 60 fps) before the clip;
2. reads the frame times, converts them to demo ticks with the session's game tick offset, and picks the frame closest to `start + 64 / fps`;
3. cuts there with stream copy. H.264/H.265 takes get forced IDR frames (`-force_key_frames expr:between(n,a,b) -forced-idr 1`) over the frames where that cut can fall (lead - 4 to lead + 16), so no re-encoding is needed;
4. stores `sync.skipped_frames` and `sync.error_frames` (how far the first frame is from the ideal time) in `highlight.json`.

Results:

| Check | Result |
|---|---|
| Camera export in CS2 | Works with screen recording; exactly one line per recorded video frame (8 takes + 20 clips), evenly spaced at 64/fps ticks. |
| Where the clip starts | Recorded frame 13-15 depending on the session and method: the 1-3 frame variation, now measured instead of assumed. |
| Frame times vs pictures | For 8 takes from 2 sessions (both pre-roll methods), the sub-frame offset estimated from the pixels against a reference matched the one predicted from the frame times within 0.1 frame. |
| Remaining error | At most 0.5 frame per clip (8 ms at 60 fps); the measured values were -0.39 to +0.23 frame. Two clips can differ by up to one frame in the worst case. |
| Fixed-step pre-roll | Gave no smaller errors than the real-time pre-roll; dropped. |

Clips recorded before this fix are re-recorded on the next run (their `highlight.json` entry has no `sync`).

**Game clock precision.** The exported frame times are 32-bit floats. About 26 minutes into a match one step is 0.12 ms, which at 240 fps (orbits, 4.2 ms per frame) made neighbouring frames look 0.273 instead of 0.267 ticks apart and failed a per-frame spacing check. The frame times are now fitted with a straight line (slope must be within 1% of 64/fps, no frame more than a quarter frame off the line), which still catches a dropped or doubled frame.

**Power loss (found 2026-12-24).** The session of 2026-11-11 ended with the PC going down mid-recording. `highlight.json` of the highlight being recorded was left as 64,128 zero bytes: it was written to a temporary file and renamed, but never flushed to disk. Now flushed (`fsync`) before the rename, with the previous version kept as `highlight.json.bak`; see [output.md](output.md).

## 14. CS2 update broke the installed HLAE (2026-12-24)

- **CONFIRMED (local):** HLAE 2.192.10 does not work with CS2 build 2000955 (it worked up to 2000943, 2026-11-11). CS2 starts, shows a message box titled `Error - AfxHookSource2` with `Problem in C:\_dev\advancedfx\AfxHookSource2\addresses.cpp:175`, and its console accepts a connection but never answers. cs2hd now reports this as an HLAE/CS2 mismatch and closes the CS2 it started (before, the failed start left CS2 running with `-insecure`).
- **CONFIRMED (source, [release notes](https://github.com/advancedfx/advancedfx/releases)):** 2.193.1 and 2.193.2 were "adjusted to CS2 update" (1.42.0.0, 1.42.0.1); the latest is 2.194.0 (2026-12-22). Not installed or tested yet.
- **CONFIRMED (local, 2026-12-24):** HLAE 2.194.0 (hook banner `AfxHookSource2 (Dec 21 2026 20:50:26)`) hooks CS2 build 2000955. cs2hd now needs HLAE 2.193.0 or newer, because 2.193.0 changed the ffmpeg preset syntax:
  - Preset: `mirv_streams settings add ffmpeg <name> "<args> {QUOTE}{AFX_OUTPUT_FILE}{QUOTE}"`, then `mirv_streams settings edit <name> path "{RECORD_PATH}\{TAKE}{TAKE_NUMBER}\video.mp4"` (single backslashes). The video lands in the take folder as before; `audio.wav` and `cam_main.cam` are still written there by default (`record startMovieWavPath`, `record cam path`).
  - `mirv_fix demoClock` is on by default. The game tick offset of the test demo is still 2762. Nine test takes in two CS2 sessions, and then all 20 clips of round 15, each started on exactly the same frame: 15 frames skipped at 60 fps (60 at 240 fps), error 0.00 frame, where 2.192.10 gave a different start in every session (-0.39..+0.27 frame after the cut). Pixel comparison between the two sessions: 0.00 frame apart.
  - Against the clips of 2026-11-11 (HLAE 2.192.10): killer POV 0.10 frame apart by pixels (frame times predicted 0.14); the overhead and a victim close-up, both free-camera paths, match frame for frame at 12 points. So the time base of `mirv_campath` did not move.
  - Orbits (240 fps, slow motion): 4 of 4 recorded and cut by frame times (error 0.00) - the first in-game check of the straight-line fit from section 13. Checked by frame times and by looking at a contact sheet, not by a pixel comparison with another take.
  - Sound: the 14 other normal-speed clips of round 15 are within 0.23 frame of the killer POV by audio cross-correlation.
  - The early start and the cut by frame times stay in: with `demoClock` they always cut the same 15 frames, and they still protect a session where that fix is off or behaves differently.
