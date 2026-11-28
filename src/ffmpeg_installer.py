"""Resolve the FFmpeg toolchain configured by the macOS launcher."""

import shutil


def _require(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"{name} is missing. Run Start.command to repair setup.")
    return path


def get_ffmpeg_path() -> str:
    return _require("ffmpeg")


def get_ffprobe_path() -> str:
    return _require("ffprobe")
