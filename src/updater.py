"""
Auto-updater for yt-dlp
=======================

Updates the **system yt-dlp executable**, which is what the app actually
drives for downloads and metadata (see :mod:`src.ytdlp_engine`).

Checks for updates on startup (at most once per 7 days) and runs the
update in a background thread so the app launches immediately. Unlike
the old design, this works inside the PyInstaller-frozen exe too,
because we update the external executable - never the bundled module.

The last-check timestamp is stored in a small JSON file in the user's
home directory so we don't check more than once per week.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Optional

from . import ytdlp_engine

logger = logging.getLogger(__name__)

# Check at most once per 7 days.
CHECK_INTERVAL_SECONDS = 7 * 24 * 60 * 60  # 7 days
# If an update attempt fails (offline, pip error, ...), retry after 1 day
# instead of waiting a full week.
FAILURE_RETRY_SECONDS = 24 * 60 * 60  # 1 day

# File to store the last-check timestamp.
STATE_FILE = os.path.join(os.path.expanduser("~"), ".ytdl_updater_state.json")


def _read_state() -> dict:
    """Return the persisted updater state as a dict."""
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — never crash on startup
        return {}


def _read_last_check() -> float:
    """Return the timestamp of the last successful check, or 0."""
    try:
        return float(_read_state().get("last_check", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _read_last_failure() -> float:
    """Return the timestamp of the last failed attempt, or 0."""
    try:
        return float(_read_state().get("last_failure", 0) or 0)
    except (TypeError, ValueError):
        return 0.0


def _write_state(**updates) -> None:
    """Merge *updates* into the state file atomically."""
    data = _read_state()
    data.update(updates)
    tmp = STATE_FILE + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f)
        for attempt in range(4):
            try:
                os.replace(tmp, STATE_FILE)
                return
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.15 * (attempt + 1))
    except OSError as exc:
        logger.warning("Could not write updater state: %s", exc)
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _write_last_check(timestamp: float) -> None:
    """Record a successful update check."""
    _write_state(last_check=timestamp, last_failure=0)


def _write_last_failure(timestamp: float) -> None:
    """Record a failed attempt without postponing success retries."""
    _write_state(last_failure=timestamp)


def update_now(callback=None, log=None) -> None:
    """Update system yt-dlp immediately, in a background thread.

    Parameters
    ----------
    callback:
        Optional callable invoked with ``(ok: bool, message: str)``
        from the worker thread. The caller must not touch Tk widgets
        directly - schedule on the main thread via ``after()``.
    log:
        Optional callable receiving progress strings as the update runs.
    """
    def _worker():
        ok, message = ytdlp_engine.update_self(log=log)
        # Record success/failure separately: a failed attempt should be
        # retried after a day, not postponed for the full weekly interval.
        if ok:
            _write_last_check(time.time())
        else:
            _write_last_failure(time.time())
        if callback:
            try:
                callback(ok, message)
            except Exception:  # noqa: BLE001
                logger.debug("Update callback failed", exc_info=True)

    threading.Thread(target=_worker, daemon=True).start()


def check_and_update_async(callback=None) -> None:
    """Check if an update is due; if so run it in a background thread.

    Parameters
    ----------
    callback:
        Optional callable invoked with the new version string (or None
        if the update failed / wasn't needed). Called from the worker
        thread, so the caller must not touch Tk widgets directly.
    """
    now = time.time()
    last_check = _read_last_check()
    last_failure = _read_last_failure()
    if now - last_check < CHECK_INTERVAL_SECONDS:
        # Not due yet.
        logger.debug("yt-dlp update not due (last checked %d seconds ago)",
                     int(now - last_check))
        if callback:
            callback(None)
        return
    if now - last_failure < FAILURE_RETRY_SECONDS:
        logger.debug("yt-dlp update failed recently; retrying later")
        if callback:
            callback(None)
        return

    def _worker():
        logger.info("Checking for yt-dlp updates...")
        result_ok, message = ytdlp_engine.update_self()
        if result_ok:
            _write_last_check(now)
        else:
            _write_last_failure(now)
        new_version = ytdlp_engine.get_version() if result_ok else None
        if "updated to" in message and new_version:
            logger.info("yt-dlp updated: %s", new_version)
            if callback:
                try:
                    callback(new_version)
                except Exception:  # noqa: BLE001
                    logger.debug("Update callback failed", exc_info=True)

    threading.Thread(target=_worker, daemon=True).start()
