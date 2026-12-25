"""Video presets: what HLAE pipes into ffmpeg while recording, and how a take becomes a finished clip.

Every take is recorded a little early and a little long, then cut with stream copy to the frame that shows
the clip's first tick and to exactly the clip's frame count. Stream copy is only frame-exact without
B-frames (-bf 0) and can only start on a keyframe that nothing before it is referenced from, so H.264/H.265
takes get forced IDR frames where the cut can fall (ProRes and DNxHR are intra-only).
"""

from __future__ import annotations

import json
import subprocess
from dataclasses import dataclass
from pathlib import Path


class EncodeError(Exception):
    pass


QUALITIES = ("high", "medium", "small")


@dataclass(frozen=True)
class Codec:
    name: str
    extension: str
    template: str  # ffmpeg output options HLAE uses while recording; {q} is the quality option
    qualities: dict[str, str]  # quality -> the option that sets it (CRF or profile)
    audio_args: tuple[str, ...]  # audio codec for the finished clip
    description: str
    inter: bool = False  # frames reference earlier frames: a cut needs a forced IDR frame

    def video_args(self, quality: str = "high", keyframes: tuple[int, int] | None = None) -> str:
        """keyframes: (first, last) frame numbers to make IDR frames, where a take may be cut."""
        args = self.template.format(q=self.qualities[quality])
        if keyframes and self.inter:
            args += f" -force_key_frames expr:between(n,{keyframes[0]},{keyframes[1]}) -forced-idr 1"
        return args


CODECS = {
    "h264": Codec("h264", ".mp4", "-c:v libx264 -preset fast {q} -bf 0 -pix_fmt yuv420p",
                  {"high": "-crf 16", "medium": "-crf 20", "small": "-crf 24"},
                  ("-c:a", "aac", "-b:a", "320k"), "H.264 MP4, small files, plays everywhere", inter=True),
    "h265": Codec("h265", ".mp4", "-c:v libx265 -preset fast {q} -bf 0 -pix_fmt yuv420p -tag:v hvc1",
                  {"high": "-crf 18", "medium": "-crf 22", "small": "-crf 26"},
                  ("-c:a", "aac", "-b:a", "320k"), "H.265 MP4, smaller than H.264 at the same quality",
                  inter=True),
    "prores": Codec("prores", ".mov", "-c:v prores_ks {q} -pix_fmt yuv422p10le",
                    {"high": "-profile:v 3", "medium": "-profile:v 2", "small": "-profile:v 1"},  # 422 HQ / 422 / LT
                    ("-c:a", "pcm_s16le"), "ProRes 422 MOV, editing format (large)"),
    "dnxhr": Codec("dnxhr", ".mov", "-c:v dnxhd {q} -pix_fmt yuv422p",
                   {"high": "-profile:v dnxhr_hq", "medium": "-profile:v dnxhr_sq", "small": "-profile:v dnxhr_lb"},
                   ("-c:a", "pcm_s16le"), "DNxHR MOV, editing format (large)"),
}


def hlae_preset(codec: Codec, quality: str = "high", keyframes: tuple[int, int] | None = None) -> str:
    """The argument of `mirv_streams settings add ffmpeg <name> "<...>"`.

    Needs HLAE 2.193.0 or newer: {AFX_OUTPUT_FILE} and the output path templates do not exist before."""
    return f"{codec.video_args(quality, keyframes)} {{QUOTE}}{{AFX_OUTPUT_FILE}}{{QUOTE}}"


def hlae_output_path(codec: Codec) -> str:
    """The argument of `mirv_streams settings edit <name> path "<...>"`: the video goes into the take folder,
    next to audio.wav and cam_main.cam."""
    return f"{{RECORD_PATH}}\\{{TAKE}}{{TAKE_NUMBER}}\\video{codec.extension}"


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


def finish_clip(ffmpeg: str, video: Path, audio: Path | None, out: Path, codec: Codec, frames: int, tc: str,
                skip: int = 0, fps: int = 60) -> None:
    """Drop the first `skip` frames, keep `frames`, add the game audio (cut the same way, padded to match) and
    a timecode. Frame `skip` must be a keyframe that nothing before it is referenced from."""
    cmd = [ffmpeg, "-y", "-v", "error", "-i", str(video)]
    if audio is not None:
        cmd += ["-i", str(audio), "-map", "0:v:0", "-map", "1:a:0", *codec.audio_args, "-af", "apad", "-shortest"]
    else:
        cmd += ["-map", "0:v:0"]
    if skip:
        # As an output option, -ss drops packets before that time (video and audio alike). A tenth of a
        # millisecond early, so float rounding cannot drop frame `skip` itself.
        cmd += ["-ss", f"{max(0.0, skip / fps - 1e-4):.6f}"]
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
