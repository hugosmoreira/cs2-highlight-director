"""Video presets: what HLAE pipes into ffmpeg while recording, and how a take becomes a finished clip.

Every take is recorded a little long and cut to exactly frame_count() frames when the audio is added,
so all angles of a highlight have the same length. Cutting with stream copy is only frame-exact
without B-frames, hence -bf 0 for H.264/H.265 (ProRes and DNxHR are intra-only).
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path


class EncodeError(Exception):
    pass


@dataclass(frozen=True)
class Codec:
    name: str
    extension: str
    video_args: str  # ffmpeg output options HLAE uses while recording
    audio_args: tuple[str, ...]  # audio codec for the finished clip
    description: str


CODECS = {
    "h264": Codec("h264", ".mp4", "-c:v libx264 -preset fast -crf 16 -bf 0 -pix_fmt yuv420p",
                  ("-c:a", "aac", "-b:a", "320k"), "H.264 MP4, small files, plays everywhere"),
    "h265": Codec("h265", ".mp4", "-c:v libx265 -preset fast -crf 18 -bf 0 -pix_fmt yuv420p -tag:v hvc1",
                  ("-c:a", "aac", "-b:a", "320k"), "H.265 MP4, smaller than H.264 at the same quality"),
    "prores": Codec("prores", ".mov", "-c:v prores_ks -profile:v 3 -pix_fmt yuv422p10le",
                    ("-c:a", "pcm_s16le"), "ProRes 422 HQ MOV, editing format (large)"),
    "dnxhr": Codec("dnxhr", ".mov", "-c:v dnxhd -profile:v dnxhr_hq -pix_fmt yuv422p",
                   ("-c:a", "pcm_s16le"), "DNxHR HQ MOV, editing format (large)"),
}


def hlae_preset(codec: Codec) -> str:
    """The argument of `mirv_streams settings add ffmpeg <name> "<...>"`."""
    return f"{codec.video_args} {{QUOTE}}{{AFX_STREAM_PATH}}\\\\video{codec.extension}{{QUOTE}}"


def timecode(tick: int, tickrate: int, fps: int) -> str:
    """Demo time of `tick` as HH:MM:SS:FF, so editors can sync angles by timecode."""
    total = round(tick * fps / tickrate)
    frames, seconds = total % fps, total // fps
    width = len(str(fps - 1))
    return f"{seconds // 3600:02d}:{seconds // 60 % 60:02d}:{seconds % 60:02d}:{frames:0{width}d}"


def count_frames(ffprobe: str, video: Path) -> int:
    """Frames in the first video stream (container count; falls back to decoding)."""
    def probe(*extra: str) -> dict:
        out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", *extra, "-of", "json", str(video)],
                             capture_output=True, text=True, check=False)
        streams = json.loads(out.stdout or "{}").get("streams") or [{}]
        return streams[0]

    value = probe("-show_entries", "stream=nb_frames").get("nb_frames")
    if not value or value == "N/A":
        value = probe("-count_frames", "-show_entries", "stream=nb_read_frames").get("nb_read_frames")
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def video_size(ffprobe: str, video: Path) -> tuple[int, int]:
    out = subprocess.run([ffprobe, "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
                          "-of", "json", str(video)], capture_output=True, text=True, check=False)
    stream = (json.loads(out.stdout or "{}").get("streams") or [{}])[0]
    return int(stream.get("width", 0)), int(stream.get("height", 0))


def finish_clip(ffmpeg: str, video: Path, audio: Path | None, out: Path, codec: Codec, frames: int, tc: str) -> None:
    """Cut the recorded video to `frames`, add the game audio (padded/cut to match) and a timecode."""
    cmd = [ffmpeg, "-y", "-v", "error", "-i", str(video)]
    if audio is not None:
        cmd += ["-i", str(audio), "-map", "0:v:0", "-map", "1:a:0", *codec.audio_args, "-af", "apad", "-shortest"]
    else:
        cmd += ["-map", "0:v:0"]
    cmd += ["-c:v", "copy", "-frames:v", str(frames), "-timecode", tc]
    if codec.extension == ".mp4":
        cmd += ["-movflags", "+faststart"]
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_name(out.stem + ".part" + out.suffix)
    result = subprocess.run([*cmd, str(tmp)], capture_output=True, text=True, check=False)
    if result.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise EncodeError(f"ffmpeg could not finish {out.name}: {result.stderr.strip()[-600:]}")
    tmp.replace(out)
