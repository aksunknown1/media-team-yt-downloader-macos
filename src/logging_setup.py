"""
Application logging setup
=========================

Writes a rotating log file in the user's home directory. The PyInstaller
build is a windowed exe with no console, so without this file a user has
no way to share diagnostics when something fails.
"""

from __future__ import annotations

import logging
import os
from logging.handlers import RotatingFileHandler

LOG_DIR = os.path.join(
    os.path.expanduser("~"), ".media_team_yt_downloader", "logs")
LOG_FILE = os.path.join(LOG_DIR, "app.log")

_configured = False


def setup_logging() -> str:
    """Configure file logging once and return the log file path."""
    global _configured
    if _configured:
        return LOG_FILE
    _configured = True
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        handler = RotatingFileHandler(
            LOG_FILE, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root = logging.getLogger()
        root.setLevel(logging.INFO)
        root.addHandler(handler)
    except OSError:
        # Logging must never prevent the app from starting.
        pass
    return LOG_FILE
