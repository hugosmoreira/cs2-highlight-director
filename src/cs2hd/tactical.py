"""Tactical 2D view of a highlight, drawn with cairo from parsed demo data (no game needed).

Frame n shows demo tick start_tick + (n + 1) * tickrate / fps, which is what HLAE's fixed-fps
recording started at start_tick shows (measured, docs/RESEARCH.md section 10). So this video lines
up frame-for-frame with the in-game angles of the same highlight in a multicam edit.
"""

from __future__ import annotations

import bisect
import math
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from statistics import median

import cairo

from .highlights import Highlight, summary
from .maps import RADAR_SIZE, MapData, Overview
from .model import CT, Kill, Match, PlayerFrame, T, Timeline

TEAM_RGB = {T: (0.93, 0.69, 0.24), CT: (0.38, 0.63, 0.96)}
BACKGROUND = (0.06, 0.07, 0.08)
KILL_RGB = (1.0, 0.27, 0.27)
GRENADE_RGB = {
    "smoke": (0.85, 0.87, 0.9), "flash": (1.0, 1.0, 1.0), "he": (1.0, 0.35, 0.25),
    "molotov": (1.0, 0.55, 0.15), "decoy": (0.6, 0.6, 0.6),
}
SMOKE_RADIUS = 144.0  # world units
FIRE_RADIUS = 120.0
CONE_LENGTH = 380.0
CONE_DEGREES = 90.0
KILL_LINE_SECONDS = 1.6
FEED_LINES = 5
FONT = "Segoe UI" if sys.platform == "win32" else "sans-serif"


class RenderError(Exception):
    pass


@dataclass
class RenderSettings:
    width: int = 1920
    height: int = 1080
    fps: int = 60
    crf: int = 18


def frame_count(start_tick: int, end_tick: int, fps: int, tickrate: int) -> int:
    return max(1, round((end_tick - start_tick) * fps / tickrate))


def frame_tick(n: int, start_tick: int, fps: int, tickrate: int) -> float:
    return start_tick + (n + 1) * tickrate / fps


def lerp_angle(a: float, b: float, t: float) -> float:
    return a + ((b - a + 180.0) % 360.0 - 180.0) * t


class View:
    """World coordinates -> output pixels for a fixed crop of the radar around the action."""

    def __init__(self, overview: Overview, focus: list[tuple[float, float]], width: int, height: int,
                 margin: float = 0.25, min_span: float = 380.0):
        self.overview = overview
        points = [overview.to_radar(x, y) for x, y in focus] or [(RADAR_SIZE / 2, RADAR_SIZE / 2)]
        xs, ys = [p[0] for p in points], [p[1] for p in points]
        cx, cy = (min(xs) + max(xs)) / 2, (min(ys) + max(ys)) / 2
        span_x, span_y = max(xs) - min(xs), max(ys) - min(ys)
        span_x = max(span_x + 2 * max(span_x * margin, 70.0), min_span)
        span_y = max(span_y + 2 * max(span_y * margin, 70.0), min_span * height / width)
        if span_x / span_y < width / height:
            span_x = span_y * width / height
        else:
            span_y = span_x * height / width
        self.scale = width / span_x  # output pixels per radar pixel
        self.x0, self.y0 = cx - span_x / 2, cy - span_y / 2

    def point(self, x: float, y: float) -> tuple[float, float]:
        rx, ry = self.overview.to_radar(x, y)
        return (rx - self.x0) * self.scale, (ry - self.y0) * self.scale

    def length(self, units: float) -> float:
        return units / self.overview.scale * self.scale


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, value))


class TacticalScene:
    def __init__(self, match: Match, highlight: Highlight, timeline: Timeline, map_data: MapData,
                 settings: RenderSettings | None = None, extra_focus: list[tuple[float, float]] | None = None):
        self.settings = settings or RenderSettings()
        self.match, self.highlight, self.timeline = match, highlight, timeline
        self.tickrate = match.tickrate
        self.start_tick = highlight.start_tick
        self.n_frames = frame_count(highlight.start_tick, highlight.end_tick, self.settings.fps, self.tickrate)
        self.kills: list[Kill] = sorted((k for k in match.kills if k.round == highlight.round), key=lambda k: k.tick)
        self.ticks = sorted(timeline.players)
        self.teams = {sid: f.team for frames in timeline.players.values() for sid, f in frames.items()}

        own = [timeline.players[t][highlight.player] for t in self.ticks[::16] if highlight.player in timeline.players[t]]
        focus = [(f.x, f.y) for f in own]
        for hk in highlight.kills:
            focus += [p[:2] for p in (hk.kill.attacker_pos, hk.kill.victim_pos) if p]
        focus += extra_focus or []
        overview = map_data.overview
        self.level = overview.level_for(median(f.z for f in own)) if own else "default"
        self.multilevel = len(overview.levels) > 1
        self.view = View(overview, focus, self.settings.width, self.settings.height)
        self.background = self._background(map_data.radars.get(self.level) or next(iter(map_data.radars.values())))
        self.title = f"ROUND {highlight.round}"
        self.subtitle = "  ·  ".join(p for p in (match.map_name, highlight.player_name, summary(highlight)) if p)

    # ------------------------------------------------------------------ setup

    def _background(self, png: Path) -> cairo.ImageSurface:
        w, h = self.settings.width, self.settings.height
        surface = cairo.ImageSurface(cairo.FORMAT_RGB24, w, h)
        ctx = cairo.Context(surface)
        ctx.set_source_rgb(*BACKGROUND)
        ctx.paint()
        radar = cairo.ImageSurface.create_from_png(str(png))
        ctx.save()
        ctx.scale(self.view.scale * RADAR_SIZE / radar.get_width(), self.view.scale * RADAR_SIZE / radar.get_height())
        ctx.translate(-self.view.x0 * radar.get_width() / RADAR_SIZE, -self.view.y0 * radar.get_height() / RADAR_SIZE)
        ctx.set_source_surface(radar, 0, 0)
        ctx.get_source().set_filter(cairo.FILTER_GOOD)
        ctx.paint_with_alpha(0.85)
        ctx.restore()
        surface.flush()
        return surface

    def preview_frame(self) -> int:
        """A frame just after the highlight's first kill."""
        tick = self.highlight.kills[0].kill.tick + self.tickrate // 3
        return int(_clamp(round((tick - self.start_tick) * self.settings.fps / self.tickrate) - 1, 0, self.n_frames - 1))

    # ------------------------------------------------------------------ data at a tick

    def players_at(self, tick: float) -> dict[str, PlayerFrame]:
        if not self.ticks:
            return {}
        i = bisect.bisect_right(self.ticks, tick) - 1
        if i < 0:
            return self.timeline.players[self.ticks[0]]
        t0 = self.ticks[i]
        f0 = self.timeline.players[t0]
        if i + 1 >= len(self.ticks):
            return f0
        t1 = self.ticks[i + 1]
        f1 = self.timeline.players[t1]
        a = (tick - t0) / (t1 - t0)
        out = {}
        for sid, p in f0.items():
            q = f1.get(sid)
            if q is None:
                out[sid] = p
                continue
            out[sid] = PlayerFrame(
                sid, p.name, p.team, p.x + (q.x - p.x) * a, p.y + (q.y - p.y) * a, p.z + (q.z - p.z) * a,
                lerp_angle(p.yaw, q.yaw, a), p.alive if a < 0.5 else q.alive,
            )
        return out

    def _alpha_for_level(self, z: float) -> float:
        if not self.multilevel:
            return 1.0
        return 1.0 if self.view.overview.level_for(z) == self.level else 0.35

    # ------------------------------------------------------------------ drawing

    def draw(self, ctx: cairo.Context, n: int) -> None:
        tick = frame_tick(n, self.start_tick, self.settings.fps, self.tickrate)
        ctx.set_source_surface(self.background, 0, 0)
        ctx.paint()
        ctx.set_line_join(cairo.LINE_JOIN_ROUND)
        ctx.set_line_cap(cairo.LINE_CAP_ROUND)
        self._effects(ctx, tick)
        self._grenades(ctx, tick)
        players = self.players_at(tick)
        alive = [p for p in players.values() if p.alive]
        for p in alive:
            self._cone(ctx, p)
        self._dead(ctx, tick)
        self._kill_lines(ctx, tick)
        for p in sorted(alive, key=lambda p: p.steamid == self.highlight.player):
            self._player(ctx, p)
        self._hud(ctx, tick)

    def _effects(self, ctx: cairo.Context, tick: float) -> None:
        tr = self.tickrate
        for e in self.timeline.effects:
            if not e.start_tick <= tick <= e.end_tick:
                continue
            x, y = self.view.point(e.x, e.y)
            age = (tick - e.start_tick) / tr
            left = (e.end_tick - tick) / tr
            fade = _clamp(min(age / 0.4, left / 0.8), 0.0, 1.0)
            if e.kind in ("smoke", "fire"):
                radius = self.view.length(SMOKE_RADIUS if e.kind == "smoke" else FIRE_RADIUS) * _clamp(age / 0.5, 0.2, 1)
                fill, edge = (((0.78, 0.8, 0.83), 0.55), ((0.95, 0.96, 0.98), 0.6)) if e.kind == "smoke" else \
                    (((1.0, 0.42, 0.12), 0.38), ((1.0, 0.6, 0.25), 0.7))
                ctx.arc(x, y, radius, 0, 2 * math.pi)
                ctx.set_source_rgba(*fill[0], fill[1] * fade)
                ctx.fill_preserve()
                ctx.set_source_rgba(*edge[0], edge[1] * fade)
                ctx.set_line_width(1.5)
                ctx.stroke()
            elif e.kind in ("flash", "he"):
                progress = _clamp((tick - e.start_tick) / max(1, e.end_tick - e.start_tick), 0, 1)
                radius = self.view.length(40 + (260 if e.kind == "flash" else 200) * progress)
                rgb = (1.0, 1.0, 1.0) if e.kind == "flash" else (1.0, 0.4, 0.2)
                ctx.arc(x, y, radius, 0, 2 * math.pi)
                ctx.set_source_rgba(*rgb, 0.25 * (1 - progress))
                ctx.fill_preserve()
                ctx.set_source_rgba(*rgb, 0.9 * (1 - progress))
                ctx.set_line_width(2.5)
                ctx.stroke()
            elif e.kind == "bomb":
                pulse = 0.5 + 0.5 * math.sin(age * 2 * math.pi * (1 + 2 * _clamp(1 - left / 10, 0, 1)))
                ctx.arc(x, y, 7 + 5 * pulse, 0, 2 * math.pi)
                ctx.set_source_rgba(1.0, 0.15, 0.15, 0.35 + 0.4 * pulse)
                ctx.fill()
                ctx.arc(x, y, 6, 0, 2 * math.pi)
                ctx.set_source_rgb(1.0, 0.2, 0.2)
                ctx.fill()
                self._text(ctx, "C4", x + 10, y - 8, 14, (1.0, 0.85, 0.85), bold=True)

    def _grenades(self, ctx: cairo.Context, tick: float) -> None:
        for g in self.timeline.grenades:
            ticks = [p[0] for p in g.points]
            if not g.points or tick < ticks[0] or tick > ticks[-1] + 8:
                continue
            i = bisect.bisect_right(ticks, tick)
            trail = [self.view.point(p[1], p[2]) for p in g.points[max(0, i - 96) : i]]
            if len(trail) >= 2:
                ctx.move_to(*trail[0])
                for pt in trail[1:]:
                    ctx.line_to(*pt)
                rgb = TEAM_RGB.get(self.teams.get(g.thrower or "", 0), (0.8, 0.8, 0.8))
                ctx.set_source_rgba(*rgb, 0.55)
                ctx.set_line_width(2)
                ctx.stroke()
            if trail:
                x, y = trail[-1]
                ctx.arc(x, y, 4.5, 0, 2 * math.pi)
                ctx.set_source_rgb(*GRENADE_RGB.get(g.kind, (1, 1, 1)))
                ctx.fill_preserve()
                ctx.set_source_rgb(0, 0, 0)
                ctx.set_line_width(1.2)
                ctx.stroke()

    def _cone(self, ctx: cairo.Context, p: PlayerFrame) -> None:
        x, y = self.view.point(p.x, p.y)
        length = _clamp(self.view.length(CONE_LENGTH), 40, 220)
        rgb = TEAM_RGB.get(p.team, (1, 1, 1))
        strength = 0.5 if p.steamid == self.highlight.player else 0.3
        gradient = cairo.RadialGradient(x, y, 0, x, y, length)
        gradient.add_color_stop_rgba(0, *rgb, strength * self._alpha_for_level(p.z))
        gradient.add_color_stop_rgba(1, *rgb, 0)
        heading = math.radians(-p.yaw)  # world y points up, screen y points down
        half = math.radians(CONE_DEGREES / 2)
        ctx.move_to(x, y)
        ctx.arc(x, y, length, heading - half, heading + half)
        ctx.close_path()
        ctx.set_source(gradient)
        ctx.fill()

    def _player(self, ctx: cairo.Context, p: PlayerFrame) -> None:
        x, y = self.view.point(p.x, p.y)
        me = p.steamid == self.highlight.player
        alpha = self._alpha_for_level(p.z)
        radius = _clamp(self.view.length(24), 7, 13) * (1.3 if me else 1.0)
        ctx.arc(x, y, radius, 0, 2 * math.pi)
        ctx.set_source_rgba(*TEAM_RGB.get(p.team, (1, 1, 1)), alpha)
        ctx.fill_preserve()
        outline = (1.0, 1.0, 1.0) if me else (0.05, 0.05, 0.05)
        ctx.set_source_rgba(*outline, alpha)
        ctx.set_line_width(3 if me else 2)
        ctx.stroke()
        heading = math.radians(-p.yaw)
        ctx.move_to(x + math.cos(heading) * radius * 0.4, y + math.sin(heading) * radius * 0.4)
        ctx.line_to(x + math.cos(heading) * radius * 1.6, y + math.sin(heading) * radius * 1.6)
        ctx.set_source_rgba(1, 1, 1, 0.9 * alpha)
        ctx.set_line_width(2.5)
        ctx.stroke()
        self._text(ctx, p.name[:18], x + radius + 6, y - radius - 2, 17 if me else 14,
                   (1, 1, 1) if me else (0.9, 0.9, 0.9), bold=me, alpha=alpha)

    def _dead(self, ctx: cairo.Context, tick: float) -> None:
        for k in self.kills:
            if k.tick > tick or k.victim_pos is None:
                continue
            x, y = self.view.point(k.victim_pos[0], k.victim_pos[1])
            size = _clamp(self.view.length(16), 5, 9)
            ctx.move_to(x - size, y - size)
            ctx.line_to(x + size, y + size)
            ctx.move_to(x + size, y - size)
            ctx.line_to(x - size, y + size)
            ctx.set_source_rgba(*TEAM_RGB.get(k.victim_team, (1, 1, 1)), 0.75 * self._alpha_for_level(k.victim_pos[2]))
            ctx.set_line_width(3)
            ctx.stroke()

    def _kill_lines(self, ctx: cairo.Context, tick: float) -> None:
        for k in self.kills:
            age = (tick - k.tick) / self.tickrate
            if not 0 <= age <= KILL_LINE_SECONDS or not (k.attacker_pos and k.victim_pos):
                continue
            fade = 1 - age / KILL_LINE_SECONDS
            mine = k.attacker == self.highlight.player
            ax, ay = self.view.point(k.attacker_pos[0], k.attacker_pos[1])
            vx, vy = self.view.point(k.victim_pos[0], k.victim_pos[1])
            ctx.move_to(ax, ay)
            ctx.line_to(vx, vy)
            ctx.set_source_rgba(*(KILL_RGB if mine else (1, 1, 1)), (0.95 if mine else 0.5) * fade)
            ctx.set_line_width(3.5 if mine else 2)
            ctx.stroke()
            ctx.arc(vx, vy, 8 + 30 * (age / KILL_LINE_SECONDS), 0, 2 * math.pi)
            ctx.set_source_rgba(*KILL_RGB, 0.8 * fade)
            ctx.set_line_width(2)
            ctx.stroke()

    def _text(self, ctx: cairo.Context, text: str, x: float, y: float, size: float, rgb, *, bold: bool = False,
              alpha: float = 1.0) -> float:
        """Draw text with a soft shadow; returns its width."""
        ctx.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(size)
        ctx.set_source_rgba(0, 0, 0, 0.75 * alpha)
        ctx.move_to(x + 1.5, y + 1.5)
        ctx.show_text(text)
        ctx.set_source_rgba(*rgb, alpha)
        ctx.move_to(x, y)
        ctx.show_text(text)
        ctx.new_path()  # show_text leaves a current point; the next arc() would draw a line from it
        return ctx.text_extents(text).x_advance

    def _measure(self, ctx: cairo.Context, text: str, size: float, bold: bool = False) -> float:
        ctx.select_font_face(FONT, cairo.FONT_SLANT_NORMAL, cairo.FONT_WEIGHT_BOLD if bold else cairo.FONT_WEIGHT_NORMAL)
        ctx.set_font_size(size)
        return ctx.text_extents(text).x_advance

    def _panel(self, ctx: cairo.Context, x: float, y: float, w: float, h: float, rgba, radius: float = 8) -> None:
        ctx.new_sub_path()
        ctx.arc(x + w - radius, y + radius, radius, -math.pi / 2, 0)
        ctx.arc(x + w - radius, y + h - radius, radius, 0, math.pi / 2)
        ctx.arc(x + radius, y + h - radius, radius, math.pi / 2, math.pi)
        ctx.arc(x + radius, y + radius, radius, math.pi, 3 * math.pi / 2)
        ctx.close_path()
        ctx.set_source_rgba(*rgba)
        ctx.fill()

    def _hud(self, ctx: cairo.Context, tick: float) -> None:
        w = self.settings.width
        s = self.settings.height / 1080  # sizes are designed for 1080p
        title_w = max(self._measure(ctx, self.title, 40 * s, True), self._measure(ctx, self.subtitle, 21 * s))
        self._panel(ctx, 24 * s, 24 * s, title_w + 40 * s, 96 * s, (0, 0, 0, 0.55))
        self._text(ctx, self.title, 44 * s, 72 * s, 40 * s, (1, 1, 1), bold=True)
        self._text(ctx, self.subtitle, 44 * s, 104 * s, 21 * s, (0.85, 0.85, 0.85))

        feed = [k for k in self.kills if k.tick <= tick][-FEED_LINES:]
        y = 30 * s
        size = 20 * s
        for k in feed:
            mine = k.attacker == self.highlight.player
            attacker = (k.attacker_name or "world")[:16]
            victim = k.victim_name[:16]
            weapon = k.weapon + (" HS" if k.headshot else "")
            gap = 14 * s
            parts = [(attacker, True), (weapon, False), (victim, True)]
            width = sum(self._measure(ctx, t, size, b) for t, b in parts) + 2 * gap
            fade = _clamp((tick - k.tick) / (0.25 * self.tickrate), 0, 1)
            x = w - 24 * s - width - 24 * s
            self._panel(ctx, x, y, width + 24 * s, 34 * s, (0.45, 0.05, 0.05, 0.75 * fade) if mine else (0, 0, 0, 0.6 * fade), 6)
            cx = x + 12 * s
            baseline = y + 24 * s
            cx += self._text(ctx, attacker, cx, baseline, size, TEAM_RGB.get(k.attacker_team or 0, (0.8, 0.8, 0.8)),
                             bold=True, alpha=fade) + gap
            cx += self._text(ctx, weapon, cx, baseline, size, (0.8, 0.8, 0.8), alpha=fade) + gap
            self._text(ctx, victim, cx, baseline, size, TEAM_RGB.get(k.victim_team, (0.8, 0.8, 0.8)), bold=True, alpha=fade)
            y += 40 * s


CAMERA_RGB = (0.3, 0.95, 0.95)


def draw_cameras(scene: TacticalScene, ctx: cairo.Context, cameras: list[tuple[str, list]]) -> None:
    """Free cameras as seen from above: path, position, view cone and name. cameras: (label, keys)."""
    for label, keys in cameras:
        points = [scene.view.point(k.pose.x, k.pose.y) for k in keys]
        if len(points) > 1:
            ctx.move_to(*points[0])
            for p in points[1:]:
                ctx.line_to(*p)
            ctx.set_source_rgba(*CAMERA_RGB, 0.7)
            ctx.set_line_width(2)
            ctx.stroke()
        pose = keys[0].pose
        x, y = points[0]
        heading, half = math.radians(-pose.yaw), math.radians(pose.fov / 2)
        ctx.move_to(x, y)
        ctx.arc(x, y, 70, heading - half, heading + half)
        ctx.close_path()
        ctx.set_source_rgba(*CAMERA_RGB, 0.22)
        ctx.fill()
        ctx.arc(x, y, 6, 0, 2 * math.pi)
        ctx.set_source_rgb(*CAMERA_RGB)
        ctx.fill()
        scene._text(ctx, label, x + 9, y + 18, 14, CAMERA_RGB, bold=True)


def render_still(scene: TacticalScene, frame: int, out: Path, cameras: list[tuple[str, list]] | None = None) -> None:
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, scene.settings.width, scene.settings.height)
    ctx = cairo.Context(surface)
    scene.draw(ctx, frame)
    if cameras:
        draw_cameras(scene, ctx, cameras)
    out.parent.mkdir(parents=True, exist_ok=True)
    surface.write_to_png(str(out))


def render_video(scene: TacticalScene, out: Path, ffmpeg: str, video_args: list[str] | None = None,
                 timecode: str | None = None) -> int:
    """Encode all frames with ffmpeg (default H.264 yuv420p). Returns the number of frames written."""
    st = scene.settings
    out.parent.mkdir(parents=True, exist_ok=True)
    codec = video_args or ["-c:v", "libx264", "-preset", "medium", "-crf", str(st.crf), "-pix_fmt", "yuv420p"]
    cmd = [
        ffmpeg, "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgra", "-s", f"{st.width}x{st.height}",
        "-r", str(st.fps), "-i", "-", *codec, *(["-timecode", timecode] if timecode else []),
        *(["-movflags", "+faststart"] if out.suffix == ".mp4" else []), str(out),
    ]
    surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, st.width, st.height)  # BGRA in memory on little-endian
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdin is not None and proc.stderr is not None
    try:
        for n in range(scene.n_frames):
            scene.draw(cairo.Context(surface), n)
            surface.flush()
            proc.stdin.write(surface.get_data())
        proc.stdin.close()
    except BrokenPipeError:
        pass
    error = proc.stderr.read().decode(errors="replace")
    if proc.wait() != 0:
        raise RenderError(f"ffmpeg failed: {error.strip()[-800:]}")
    return scene.n_frames
