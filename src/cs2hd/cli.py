"""Command line interface: cs2hd demos | players | highlights."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from collections import Counter
from pathlib import Path

import dataclasses

from . import __version__
from .capture import ANGLES, FPS_CHOICES, HUD_MODES, KILL_CLIPS, CaptureError, Tools, capture, pending, plan_takes
from .config import Config, ConfigError, load_config
from .encode import CODECS, QUALITIES, EncodeError
from .game import GameError, LaunchOptions
from .geometry import GeometryError, load_geometry
from .highlights import Highlight, detect, summary, to_json
from .hlae import HlaeError, find_hlae, use_ffmpeg
from .maps import MapDataError, cs2_build, load_map
from .shots import Failed, Placer, RecipeError, Shot, load_recipes
from .model import TEAM_NAMES, Match
from .parse import DemoParseError, parse_demo, parse_timeline, player_slots
from .platform import app_dir, cache_dir, steam_root
from .steam import DemoFile, cs2_dir, default_demo_dirs, find_demos, logged_in_steamid
from .tactical import RenderError, RenderSettings, TacticalScene, render_still, render_video


class CliError(Exception):
    pass


def _demos(config: Config) -> list[DemoFile]:
    return find_demos(default_demo_dirs() + config.demo_dirs)


def resolve_demo(arg: str, config: Config) -> Path:
    """A path, a number from `cs2hd demos`, or `latest`."""
    path = Path(arg)
    if path.is_file():
        return path
    if arg == "latest" or arg.isdigit():
        demos = _demos(config)
        index = 0 if arg == "latest" else int(arg) - 1
        if not demos:
            raise CliError("no demos found in CS2's folders (see `cs2hd demos`)")
        if not 0 <= index < len(demos):
            raise CliError(f"demo number must be 1-{len(demos)}")
        return demos[index].path
    raise CliError(f"demo not found: {arg}")


def _clock(ticks: int, tickrate: int) -> str:
    seconds = max(0, ticks) // tickrate
    return f"{seconds // 60}:{seconds % 60:02d}"


def print_highlights(match: Match, highlights: list[Highlight], show_player: bool) -> None:
    tr = match.tickrate
    rows = []
    for rank, h in enumerate(highlights, start=1):
        weapons = Counter(hk.kill.weapon for hk in h.kills)
        row = [
            str(rank),
            f"{h.score:.1f}",
            str(h.round),
            _clock(h.kills[0].kill.tick - h.round_freeze_end_tick, tr),
            f"{(h.end_tick - h.start_tick) / tr:.1f}s",
        ]
        if show_player:
            row.append(f"{h.player_name[:16]} ({TEAM_NAMES.get(h.team, '?')})")
        row += [
            str(len(h.kills)),
            " ".join(f"{w}x{c}" if c > 1 else w for w, c in weapons.items()),
            summary(h),
        ]
        rows.append(row)
    header = ["#", "score", "rnd", "time", "clip"] + (["player"] if show_player else []) + ["k", "weapons", "what"]
    widths = [max(len(r[i]) for r in [header, *rows]) for i in range(len(header))]
    for line in [header, *rows]:
        print("  ".join(cell.ljust(widths[i]) if i >= 5 else cell.rjust(widths[i]) for i, cell in enumerate(line)).rstrip())


def cmd_demos(args: argparse.Namespace, config: Config) -> int:
    dirs = default_demo_dirs() + config.demo_dirs
    if not dirs:
        raise CliError("CS2 not found via Steam; add folders to demo_dirs in config.toml")
    demos = find_demos(dirs)
    for folder in dirs:
        print(f"scanning {folder}")
    if not demos:
        print("no demos found")
        return 0
    for i, demo in enumerate(demos[: args.limit], start=1):
        info = "" if demo.path.with_suffix(".dem.info").is_file() else "  (no .dem.info)"
        print(f"{i:3}  {demo.modified:%Y-%m-%d %H:%M}  {demo.size / 2**20:6.0f} MB  {demo.path.name}{info}")
    if len(demos) > args.limit:
        print(f"... {len(demos) - args.limit} more (use --limit)")
    return 0


def cmd_players(args: argparse.Namespace, config: Config) -> int:
    match = parse_demo(resolve_demo(args.demo, config))
    kills = Counter(k.attacker for k in match.kills if k.is_player_kill)
    deaths = Counter(k.victim for k in match.kills)
    last_team = {}
    for k in match.kills:
        last_team[k.victim] = k.victim_team
        if k.attacker and k.attacker_team:
            last_team[k.attacker] = k.attacker_team
    print(f"{match.map_name}, {len(match.rounds)} rounds, {Path(match.demo_path).name}")
    for p in sorted(match.players.values(), key=lambda p: (last_team.get(p.steamid, 0), -kills[p.steamid])):
        you = "  <- you" if p.steamid == config.steamid64 else ""
        team = TEAM_NAMES.get(last_team.get(p.steamid, 0), "-")
        print(f"{p.steamid}  {team:2}  {kills[p.steamid]:3} K {deaths[p.steamid]:3} D  {p.name}{you}")
    return 0


def _chosen_player(match: Match, args: argparse.Namespace, config: Config) -> str | None:
    """SteamID64 from --player or the config; None for --all."""
    if args.all:
        return None
    wanted = args.player or config.steamid64
    if wanted is None:
        hint = logged_in_steamid()
        msg = "no player chosen: set steamid64 in config.toml, or pass --player or --all"
        if hint:
            msg += f"\n(the Steam account on this PC is {hint[0]}, '{hint[1]}')"
        raise CliError(msg)
    return _find_player(match, wanted)


def cmd_highlights(args: argparse.Namespace, config: Config) -> int:
    match = parse_demo(resolve_demo(args.demo, config))
    player = _chosen_player(match, args, config)
    found = detect(match, config.highlights, player)
    highlights = [h for h in found if h.score >= args.min_score][: args.top]
    who = f"{match.players[player].name} ({player})" if player else "all players"
    print(f"{match.map_name}, {len(match.rounds)} rounds, {who}: showing {len(highlights)} of {len(found)} highlights\n")
    if highlights:
        print_highlights(match, highlights, show_player=player is None)
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        doc = to_json(match, highlights, config.highlights, player)
        args.json.write_text(json.dumps(doc, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"\nwrote {args.json}")
    return 0


def _size(text: str) -> tuple[int, int]:
    try:
        w, h = (int(v) for v in text.lower().split("x"))
    except ValueError:
        raise argparse.ArgumentTypeError("size must look like 1920x1080") from None
    if w < 320 or h < 180 or w % 2 or h % 2:
        raise argparse.ArgumentTypeError("size must be even and at least 320x180")
    return w, h


def cmd_tactical(args: argparse.Namespace, config: Config) -> int:
    demo = resolve_demo(args.demo, config)
    match = parse_demo(demo)
    found = detect(match, config.highlights, _chosen_player(match, args, config))
    if not found:
        raise CliError("no highlights for that player in this demo")
    if args.id:
        h = next((h for h in found if h.id == args.id), None)
        if h is None:
            raise CliError(f"no highlight {args.id} (see `cs2hd highlights --json`)")
    else:
        if not 1 <= args.rank <= len(found):
            raise CliError(f"--rank must be 1-{len(found)}")
        h = found[args.rank - 1]

    cs2 = config.cs2_dir or cs2_dir()
    if cs2 is None:
        raise CliError("CS2 install not found; set cs2_dir in config.toml")
    map_data = load_map(match.map_name, cs2, cache_dir())
    timeline = parse_timeline(demo, h.start_tick, h.end_tick)
    width, height = args.size
    scene = TacticalScene(match, h, timeline, map_data, RenderSettings(width, height, args.fps))
    suffix = ".png" if args.still else ".mp4"
    out = args.out or Path("output") / demo.stem / h.id / f"{h.id}_tactical_2d{suffix}"
    print(f"round {h.round}, {h.player_name}: {summary(h)}  ({(h.end_tick - h.start_tick) / match.tickrate:.1f} s)")
    started = time.perf_counter()
    if args.still:
        render_still(scene, scene.preview_frame(), out)
    else:
        ffmpeg = config.ffmpeg or shutil.which("ffmpeg")
        if not ffmpeg:
            raise CliError("ffmpeg not found on PATH; install it or set ffmpeg in config.toml")
        frames = render_video(scene, out, ffmpeg)
        elapsed = time.perf_counter() - started
        print(f"{frames} frames at {args.fps} fps in {elapsed:.1f} s ({frames / elapsed:.0f} fps)")
    print(f"wrote {out}")
    return 0


def _select(found: list[Highlight], args: argparse.Namespace) -> list[tuple[int, Highlight]]:
    ranked = list(enumerate(found, start=1))
    if args.id:
        chosen = [(r, h) for r, h in ranked if h.id in args.id]
        missing = sorted(set(args.id) - {h.id for _, h in chosen})
        if missing:
            raise CliError(f"no highlight {', '.join(missing)} for this player (see `cs2hd highlights`)")
        return chosen
    if args.rank:
        bad = [r for r in args.rank if not 1 <= r <= len(found)]
        if bad:
            raise CliError(f"--rank must be 1-{len(found)}")
        return [ranked[r - 1] for r in sorted(set(args.rank))]
    return [(r, h) for r, h in ranked if h.score >= args.min_score][: args.top]


def _tool(configured: str | None, name: str) -> str:
    found = configured or shutil.which(name)
    if not found:
        raise CliError(f"{name} not found on PATH; install ffmpeg or set ffmpeg in config.toml")
    return found


def cmd_render(args: argparse.Namespace, config: Config) -> int:
    demo = resolve_demo(args.demo, config).resolve()
    match = parse_demo(demo)
    chosen = _select(detect(match, config.highlights, _chosen_player(match, args, config)), args)
    if not chosen:
        raise CliError("no highlights to render (lower --min-score or pick --rank/--id)")

    overrides = {k: v for k, v in {
        "fps": args.fps, "codec": args.codec, "quality": args.quality, "kill_clips": args.kill_clips, "hud": args.hud, "viewmodel": args.viewmodel,
        "crosshair": args.crosshair, "angles": tuple(args.angles.split(",")) if args.angles else None,
        "width": args.size[0] if args.size else None, "height": args.size[1] if args.size else None,
    }.items() if v is not None}
    settings = dataclasses.replace(config.capture, **overrides)
    recipes = load_recipes(config.recipes_dir)
    try:
        settings.validate(known_angles=[*ANGLES, *recipes])
    except ValueError as e:
        raise CliError(str(e)) from None

    out_root = (args.out or Path("output") / demo.stem).resolve()
    slots = player_slots(demo, [h.start_tick for _, h in chosen])
    shots = _place_shots(match, demo, [h for _, h in chosen], [a for a in settings.angles if a in recipes], recipes,
                         config)
    takes = plan_takes(chosen, slots, settings, out_root, shots=shots, tickrate=match.tickrate)
    todo = [t for t in (takes if args.force else pending(match, takes, settings, out_root, print)) if not t.skip_reason]
    in_game_seconds = sum((t.end_tick - t.start_tick) / match.tickrate * t.slow_motion for t in todo if t.in_game)
    print(f"{match.map_name}: {len(chosen)} highlight(s), {len(takes)} clip(s), {len(todo)} to make "
          f"({in_game_seconds:.0f} s of in-game recording) -> {out_root}")
    for rank, h in chosen:
        angles = [t.angle + (" (no camera spot)" if t.skip_reason else "" if t in todo else " (done)")
                  for t in takes if t.highlight is h]
        print(f"  #{rank} {h.id}  {summary(h)}  {(h.end_tick - h.start_tick) / match.tickrate:.1f} s: {', '.join(angles)}")
    if args.dry_run or not todo:
        return 0

    tools = Tools(_tool(config.ffmpeg, "ffmpeg"), _tool(None, "ffprobe") if not config.ffmpeg
                  else str(Path(config.ffmpeg).with_name("ffprobe" + Path(config.ffmpeg).suffix)))
    cs2 = config.cs2_dir or cs2_dir()
    if any(not t.in_game for t in todo):
        if cs2 is None:
            raise CliError("CS2 install not found (needed for the radar); set cs2_dir in config.toml")
        tools.map_data = load_map(match.map_name, cs2, cache_dir())
    if any(t.in_game for t in todo):
        if cs2 is None:
            raise CliError("CS2 install not found; set cs2_dir in config.toml")
        hlae = find_hlae(config.hlae)
        use_ffmpeg(hlae, tools.ffmpeg)
        steam = steam_root()
        if steam is None:
            raise CliError("Steam not found")
        tools.launch = LaunchOptions(hlae, cs2 / "game" / "bin" / "win64" / "cs2.exe", steam, app_dir() / "cs2cfg",
                                     settings.width, settings.height)
        print("\nStarting CS2 through HLAE with -insecure (VAC off). Do not join online servers until it closes.\n")
    started = time.perf_counter()
    counts = capture(match, demo, takes, settings, tools, out_root, force=args.force, keep_raw=args.keep_raw)
    print(f"\n{counts['done']} made, {counts['skipped']} already done, {counts['failed']} failed "
          f"in {time.perf_counter() - started:.0f} s -> {out_root}")
    return 1 if counts["failed"] else 0


def _place_shots(match: Match, demo: Path, highlights: list[Highlight], names: list[str], recipes: dict,
                 config: Config) -> dict[str, dict[str, list]]:
    """highlight id -> recipe name -> placed shots (or Failed with reasons)."""
    if not names:
        return {}
    cs2 = config.cs2_dir or cs2_dir()
    if cs2 is None:
        raise CliError("CS2 install not found (free cameras need its map collision); set cs2_dir in config.toml")
    geometry = load_geometry(match.map_name, cs2, cache_dir(), cs2_build(cs2), config.source2viewer)
    placed = {}
    for h in highlights:
        placer = Placer(h, parse_timeline(demo, h.start_tick, h.end_tick), geometry, recipes, match.tickrate)
        placed[h.id] = {name: placer.shots(name) for name in names}
    return placed


def cmd_shots(args: argparse.Namespace, config: Config) -> int:
    demo = resolve_demo(args.demo, config).resolve()
    match = parse_demo(demo)
    found = detect(match, config.highlights, _chosen_player(match, args, config))
    if args.id:
        h = next((h for h in found if h.id == args.id), None)
        if h is None:
            raise CliError(f"no highlight {args.id}")
    else:
        if not 1 <= args.rank <= len(found):
            raise CliError(f"--rank must be 1-{len(found)}")
        h = found[args.rank - 1]
    recipes = load_recipes(config.recipes_dir)
    names = args.angles.split(",") if args.angles else list(recipes)
    unknown = sorted(set(names) - set(recipes))
    if unknown:
        raise CliError(f"unknown recipes {', '.join(unknown)} (known: {', '.join(recipes)})")
    placed = _place_shots(match, demo, [h], names, recipes, config)[h.id]
    print(f"{h.id}: {summary(h)}")
    cameras, shown = [], set()
    for name in names:
        for shot in placed[name]:
            if isinstance(shot, Failed):
                print(f"  {shot.angle:20} no camera spot: {'; '.join(shot.reasons)}")
                continue
            if shot.instead_of:
                print(f"  {shot.instead_of:20} no camera spot ({'; '.join(shot.info.get('fallback_because', []))})"
                      f" -> {shot.angle} covers it")
            if shot.angle in shown or (shot.instead_of and shot.recipe in names):
                continue
            shown.add(shot.angle)
            p = shot.keys[0].pose
            kind = f"{len(shot.keys)} keys" if len(shot.keys) > 1 else "static"
            print(f"  {shot.angle:20} {kind}, from ({p.x:.0f}, {p.y:.0f}, {p.z:.0f}) "
                  f"pitch {p.pitch:.0f} yaw {p.yaw:.0f} fov {p.fov:.0f}"
                  + (f", {shot.slow_motion}x slow motion" if shot.slow_motion > 1 else ""))
            cameras.append((shot.angle, shot.keys))
    cs2 = config.cs2_dir or cs2_dir()
    if cameras and cs2 is not None:
        timeline = parse_timeline(demo, h.start_tick, h.end_tick)
        focus = [(k.pose.x, k.pose.y) for _, keys in cameras for k in keys]
        scene = TacticalScene(match, h, timeline, load_map(match.map_name, cs2, cache_dir()), RenderSettings(),
                              extra_focus=focus)
        out = args.preview or Path("output") / demo.stem / h.id / f"{h.id}_cameras.png"
        last = h.kills[-1].kill.tick
        render_still(scene, min(scene.n_frames - 1, round((last - h.start_tick) * 60 / match.tickrate)), out, cameras)
        print(f"wrote {out}")
    return 0


def _find_player(match: Match, wanted: str) -> str:
    if wanted in match.players:
        return wanted
    hits = [p for p in match.players.values() if wanted.lower() in p.name.lower()]
    if len(hits) == 1:
        return hits[0].steamid
    if wanted.isdigit():
        raise CliError(f"player {wanted} is not in this demo (see `cs2hd players`)")
    names = ", ".join(p.name for p in hits) if hits else "none"
    raise CliError(f"'{wanted}' matches {len(hits)} players ({names}); use a SteamID64")


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="cs2hd", description="CS2 Highlight Director")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    ap.add_argument("--config", type=Path, help="config file (default: ./config.toml or $CS2HD_CONFIG)")
    sub = ap.add_subparsers(dest="command", required=True)

    p = sub.add_parser("demos", help="list demos in CS2's folders, newest first")
    p.add_argument("--limit", type=int, default=30)
    p.set_defaults(func=cmd_demos)

    demo_help = "demo path, its number in `cs2hd demos`, or `latest`"
    p = sub.add_parser("players", help="list the players of a demo with their SteamID64")
    p.add_argument("demo", help=demo_help)
    p.set_defaults(func=cmd_players)

    p = sub.add_parser("highlights", help="detect and rank highlights")
    p.add_argument("demo", help=demo_help)
    who = p.add_mutually_exclusive_group()
    who.add_argument("--player", help="SteamID64 or part of a name (default: steamid64 from config)")
    who.add_argument("--all", action="store_true", help="every player")
    p.add_argument("--top", type=int, default=25, help="show at most this many (default 25)")
    p.add_argument("--min-score", type=float, default=0.0)
    p.add_argument("--json", type=Path, help="also write the highlights JSON here")
    p.set_defaults(func=cmd_highlights)

    p = sub.add_parser("tactical", help="render a highlight as a tactical 2D video (no game needed)")
    p.add_argument("demo", help=demo_help)
    who = p.add_mutually_exclusive_group()
    who.add_argument("--player", help="SteamID64 or part of a name (default: steamid64 from config)")
    who.add_argument("--all", action="store_true", help="rank highlights of every player")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--rank", type=int, default=1, help="highlight rank from `cs2hd highlights` (default 1)")
    which.add_argument("--id", help="highlight id, e.g. r14_76561198000000000")
    p.add_argument("--size", type=_size, default=(1920, 1080), help="WIDTHxHEIGHT (default 1920x1080)")
    p.add_argument("--fps", type=int, default=60, choices=(30, 60, 120, 240))
    p.add_argument("--still", action="store_true", help="write one PNG just after the first kill instead")
    p.add_argument("--out", type=Path, help="output file (default output/<demo>/<id>/<id>_tactical_2d.mp4)")
    p.set_defaults(func=cmd_tactical)

    p = sub.add_parser("render", help="record highlights in CS2 from several angles (needs HLAE)",
                       description="Records each highlight from every angle into output/<demo>/<id>/. "
                                   "Rerunning resumes: finished clips are skipped. CS2 runs with -insecure.")
    p.add_argument("demo", help=demo_help)
    who = p.add_mutually_exclusive_group()
    who.add_argument("--player", help="SteamID64 or part of a name (default: steamid64 from config)")
    who.add_argument("--all", action="store_true", help="rank highlights of every player")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--top", type=int, default=3, help="the N best highlights (default 3)")
    which.add_argument("--rank", type=int, nargs="+", help="highlight ranks from `cs2hd highlights`")
    which.add_argument("--id", nargs="+", help="highlight ids")
    p.add_argument("--min-score", type=float, default=0.0)
    p.add_argument("--angles", help=f"comma-separated: {','.join(ANGLES)} and recipe names such as "
                                    "victim_closeup,reverse,overhead,wide,orbit (default from config)")
    p.add_argument("--hud", choices=HUD_MODES)
    p.add_argument("--viewmodel", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--crosshair", action=argparse.BooleanOptionalAction, default=None)
    p.add_argument("--fps", type=int, choices=FPS_CHOICES)
    p.add_argument("--size", type=_size, help="WIDTHxHEIGHT (default from config, 1920x1080)")
    p.add_argument("--codec", choices=list(CODECS))
    p.add_argument("--quality", choices=QUALITIES, help="high (default), medium or small files")
    p.add_argument("--kill-clips", choices=KILL_CLIPS,
                   help="per-kill angles: a window around the kill (default) or the whole highlight")
    p.add_argument("--out", type=Path, help="output folder (default output/<demo>)")
    p.add_argument("--force", action="store_true", help="redo clips that are already done")
    p.add_argument("--keep-raw", action="store_true", help="keep HLAE's raw takes in <out>/.work")
    p.add_argument("--dry-run", action="store_true", help="show what would be recorded, start nothing")
    p.set_defaults(func=cmd_render)

    p = sub.add_parser("shots", help="place the free cameras of a highlight and preview them on the map (no game)")
    p.add_argument("demo", help=demo_help)
    who = p.add_mutually_exclusive_group()
    who.add_argument("--player", help="SteamID64 or part of a name (default: steamid64 from config)")
    who.add_argument("--all", action="store_true", help="rank highlights of every player")
    which = p.add_mutually_exclusive_group()
    which.add_argument("--rank", type=int, default=1)
    which.add_argument("--id")
    p.add_argument("--angles", help="comma-separated recipe names (default: all recipes)")
    p.add_argument("--preview", type=Path, help="PNG path (default output/<demo>/<id>/<id>_cameras.png)")
    p.set_defaults(func=cmd_shots)
    return ap


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # player names in a non-UTF-8 console
    args = build_parser().parse_args(argv)
    try:
        return args.func(args, load_config(args.config))
    except (CliError, ConfigError, DemoParseError, MapDataError, RenderError, CaptureError, GameError, HlaeError,
            EncodeError, GeometryError, RecipeError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
