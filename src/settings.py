"""
Small persistent settings store
===============================

Stores the user's last download folder, cookies file, conversion
options and quality preset in a JSON file in the home directory.

Deliberately tiny: values are read once at startup, updated as the user
changes controls, and written atomically so a crash can't leave a
half-written file.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Optional

logger = logging.getLogger(__name__)

SETTINGS_FILE = os.path.join(
    os.path.expanduser("~"), ".media_team_yt_downloader.json")

_lock = threading.Lock()
_cache: Optional[dict] = None


def _read_file() -> dict:
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — settings must never crash startup
        return {}


def _write_file(data: dict) -> None:
    tmp = SETTINGS_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        # Windows can briefly lock the target (antivirus, another app
        # instance); retry the atomic replace a few times.
        for attempt in range(4):
            try:
                os.replace(tmp, SETTINGS_FILE)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.15 * (attempt + 1))
    except OSError as exc:
        logger.warning("Could not save settings: %s", exc)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def load() -> dict:
    """Return a copy of the current settings."""
    global _cache
    if _cache is None:
        _cache = _read_file()
    return dict(_cache)


def get(key: str, default: Any = None) -> Any:
    return load().get(key, default)


def update(**values: Any) -> None:
    """Merge *values* into the settings file (atomic write)."""
    global _cache
    with _lock:
        data = load()
        data.update(values)
        _cache = data
        _write_file(data)


def set_value(key: str, value: Any) -> None:
    update(**{key: value})
