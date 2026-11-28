"""
Platform helpers
================

Cross-platform utilities for running subprocesses without popping up a
visible command window on Windows (which happens by default with
``subprocess.Popen`` on Windows GUI apps).
"""

from __future__ import annotations

import sys


def get_subprocess_kwargs(**overrides) -> dict:
    """Return subprocess kwargs that hide the cmd window on Windows.

    On Windows, ``subprocess.Popen`` shows a visible console window by
    default. This is annoying for GUI apps — every FFmpeg/ffprobe/pip
    call flashes a black cmd prompt. We prevent this by passing the
    ``CREATE_NO_WINDOW`` creation flag.

    On macOS/Linux, this is a no-op (returns empty kwargs).

    Usage::

        result = subprocess.run(
            ["ffmpeg", ...],
            **get_subprocess_kwargs(capture_output=True, text=True),
        )
    """
    kwargs = dict(overrides)
    if sys.platform.startswith("win"):
        # CREATE_NO_WINDOW = 0x08000000
        # This prevents the cmd prompt from flashing on screen.
        kwargs.setdefault("creationflags", 0x08000000)
    return kwargs
