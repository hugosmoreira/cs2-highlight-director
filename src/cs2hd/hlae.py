"""Locate HLAE (advancedfx) and build the command line that starts CS2 with it."""

from __future__ import annotations

import re
from pathlib import Path

from .platform import APP_DIR, app_dir


class HlaeError(Exception):
    pass


def _version_key(path: Path) -> tuple[int, ...]:
    return tuple(int(n) for n in re.findall(r"\d+", path.parent.name)) or (0,)


def find_hlae(configured: Path | None = None) -> Path:
    """HLAE.exe from config, else the newest one under %LOCALAPPDATA%\\cs2-highlight-director\\hlae, else Program Files."""
    if configured is not None:
        if configured.is_file():
            return configured
        raise HlaeError(f"HLAE.exe not found at {configured} (hlae in config.toml)")
    managed = app_dir() / "hlae"
    candidates = sorted(managed.glob("*/HLAE.exe"), key=_version_key, reverse=True) if managed.is_dir() else []
    candidates += [Path(r"C:\Program Files (x86)\HLAE\HLAE.exe"), Path(r"C:\Program Files\HLAE\HLAE.exe")]
    for path in candidates:
        if path.is_file():
            return path
    raise HlaeError(
        "HLAE not found. Download it from https://github.com/advancedfx/advancedfx/releases and set "
        f"hlae = '<folder>\\HLAE.exe' in config.toml (or extract it to %LOCALAPPDATA%\\{APP_DIR}\\hlae\\<version>)."
    )


def hook_dll(hlae: Path) -> Path:
    dll = hlae.parent / "x64" / "AfxHookSource2.dll"
    if not dll.is_file():
        raise HlaeError(f"{dll} is missing - is this a complete HLAE install?")
    return dll


def use_ffmpeg(hlae: Path, ffmpeg: str) -> None:
    """Point HLAE at our ffmpeg unless it ships its own (HLAE reads ffmpeg\\ffmpeg.ini, see its readme)."""
    folder = hlae.parent / "ffmpeg"
    if (folder / "bin" / "ffmpeg.exe").is_file():
        return
    folder.mkdir(exist_ok=True)
    ini = folder / "ffmpeg.ini"
    content = f"[Ffmpeg]\nPath={ffmpeg}\n"
    if not ini.is_file() or ini.read_text(encoding="utf-8", errors="replace") != content:
        ini.write_text(content, encoding="utf-8")


def launch_command(hlae: Path, cs2_exe: Path, cs2_args: str, env: dict[str, str]) -> list[str]:
    """HLAE's scripted custom-loader launch (hlae/Program.cs); env is added to CS2's environment."""
    cmd = [str(hlae), "-noGui", "-noConfig", "-autoStart", "-customLoader", "-hookDllPath", str(hook_dll(hlae)),
           "-programPath", str(cs2_exe), "-cmdLine", cs2_args]
    for key, value in env.items():
        cmd += ["-addEnv", f"{key}={value}"]
    return cmd
