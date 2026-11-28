"""
yt-dlp engine bridge
====================

Uses Homebrew's yt-dlp for metadata and downloads. Its separate update
cycle lets the app pick up extractor fixes without rebuilding the GUI.

Design notes
------------
* Downloads run as a subprocess with ``--newline`` and a machine
  readable ``--progress-template``, so progress is parsed from the
  output stream instead of needing the Python API.
* Final file paths are obtained with ``--print after_move:filepath``
  (tagged lines on stdout) — no directory scanning.
* Metadata uses ``-J`` (JSON to stdout), giving the exact same data
  shape as ``YoutubeDL.extract_info``.
* Cancellation terminates the child process.
* If no system executable exists, callers fall back to the bundled
  Python module (the original behaviour).

All public functions are thread-safe and GUI-safe (no Tk imports).
Subprocess windows are suppressed via :mod:`src.platform_utils`.
"""

from __future__ import annotations

import json
import logging
import os
import queue
import shutil
import signal
import subprocess
import threading
import time
from typing import Any, Callable, Optional

from .platform_utils import get_subprocess_kwargs

logger = logging.getLogger(__name__)

# Unit separator used inside tagged machine-readable output lines.
# Real video titles never contain ASCII control characters, so this is
# a safe field delimiter (unlike "|" which appears in many titles).
_US = chr(31)

# How long find_exe() results are cached (seconds). Short TTL means a
# freshly-installed yt-dlp is picked up without restarting the app.
_EXE_CACHE_TTL = 30.0

_exe_cache_path: Optional[str] = None
_exe_cache_time: float = 0.0


# ---------------------------------------------------------------------------
# Exceptions
# ---------------------------------------------------------------------------

class YtDlpNotFoundError(RuntimeError):
    """No usable system yt-dlp executable was found."""


class DownloadAborted(RuntimeError):
    """Raised when a subprocess download was cancelled by the user."""


def _terminate_process_tree(proc: subprocess.Popen, timeout: int = 10) -> None:
    """Stop this job's yt-dlp and FFmpeg subprocesses as one process group."""
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        pass
    except ProcessLookupError:
        return
    # A merger or postprocessor can survive even after yt-dlp exits.
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


# ---------------------------------------------------------------------------
# Executable discovery
# ---------------------------------------------------------------------------

def find_exe(rescan: bool = False) -> Optional[str]:
    """Locate a yt-dlp executable.

    The launcher adds the Homebrew installation to PATH.
    Result is cached briefly (see ``_EXE_CACHE_TTL``).

    Returns the absolute path, or ``None`` when unavailable.
    """
    global _exe_cache_path, _exe_cache_time
    now = time.time()
    if (not rescan and _exe_cache_path
            and now - _exe_cache_time < _EXE_CACHE_TTL):
        return _exe_cache_path

    exe = shutil.which("yt-dlp")
    _exe_cache_path = exe
    _exe_cache_time = now
    if exe:
        logger.debug("Using system yt-dlp: %s", exe)
    return exe


def require_exe() -> str:
    """Like :func:`find_exe` but raises when missing."""
    exe = find_exe()
    if not exe:
        raise YtDlpNotFoundError(
            "Run Start.command to install yt-dlp and reopen the app.")
    return exe


def invalidate_cache() -> None:
    """Forget the cached executable path (call after updates)."""
    global _exe_cache_path, _exe_cache_time
    _exe_cache_path = None
    _exe_cache_time = 0.0


# ---------------------------------------------------------------------------
# Version / capability probes
# ---------------------------------------------------------------------------

def get_version(exe: Optional[str] = None,
                timeout: int = 20) -> Optional[str]:
    """Return the yt-dlp version string, or None on failure."""
    exe = exe or find_exe()
    if not exe:
        return None
    try:
        result = subprocess.run(
            [exe, "--version"],
            **get_subprocess_kwargs(capture_output=True, text=True,
                                    encoding="utf-8", errors="replace",
                                    timeout=timeout, env=_child_env()),
        )
        if result.returncode == 0 and result.stdout:
            return result.stdout.strip().splitlines()[0].strip()
    except Exception:  # noqa: BLE001 — probing must never crash the caller
        logger.debug("version probe failed for %s", exe, exc_info=True)
    return None


# ---------------------------------------------------------------------------
# Shared command assembly
# ---------------------------------------------------------------------------

def _base_args(cookies_file: Optional[str]) -> list[str]:
    args = [
        "--quiet", "--no-warnings",
        # Force UTF-8 on stdout/stderr. Without this, yt-dlp encodes its
        # output using the console codepage (cp1252/ASCII) whenever the app
        # is launched from Explorer rather than a terminal - LANG/PYTHONIOENCODING
        # aren't set there. yt-dlp then replaces every non-ASCII character in
        # the path/title it prints with a SPACE, so the app receives a
        # mangled ``ENGF`` path like "E:/.../ 30052025.mp4" and reports
        # "output file was not found" even though the real, correctly-named
        # file is sitting on disk. --encoding pins it to UTF-8 unconditionally.
        "--encoding", "utf-8",
        "--socket-timeout", "30",
        "--retries", "3",
        "--fragment-retries", "3",
        "--extractor-retries", "2",
    ]
    if cookies_file:
        args += ["--cookies", cookies_file]
    return args


def _child_env() -> dict:
    """Return an env for yt-dlp child processes that forces UTF-8 I/O.

    Belt-and-braces alongside the ``--encoding utf-8`` flag: when the app
    is launched from Explorer there is no ``LANG``/``PYTHONIOENCODING``, so
    a bare yt-dlp child falls back to the cp1252 console codepage and turns
    every non-ASCII character of a title into a space. Pinning these keeps
    Hindi/Devanagari filenames intact regardless of how the app was started.
    """
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _maybe_ffmpeg_location() -> list[str]:
    """Point the child at the app-managed FFmpeg when it isn't on PATH."""
    try:
        from .ffmpeg_installer import get_ffmpeg_path
        path = get_ffmpeg_path()
    except Exception:  # noqa: BLE001
        return []
    if not path or path == "ffmpeg":
        return []  # system PATH already visible to the child
    return ["--ffmpeg-location", os.path.dirname(path)]


# ---------------------------------------------------------------------------
# Metadata (-J)
# ---------------------------------------------------------------------------

def extract_json(
    url: str,
    cookies_file: Optional[str] = None,
    flat_playlist: bool = False,
    timeout: int = 240,
    cancel_event: Optional[threading.Event] = None,
) -> dict:
    """Run ``yt-dlp -J`` and return the parsed info dict.

    Mirrors ``YoutubeDL.extract_info(download=False)`` output shape so
    :mod:`src.metadata` can consume either transparently.

    If *cancel_event* is set, the child process is terminated. This lets
    the UI actually cancel a slow metadata fetch instead of leaving it
    running in the background.
    """
    exe = require_exe()
    cmd = [exe, "-J"] + _base_args(cookies_file)
    if flat_playlist:
        cmd += ["--flat-playlist", "--playlist-end", "10000"]
    else:
        cmd += ["--no-playlist"]
    cmd += _maybe_ffmpeg_location()
    cmd.append(url)

    proc = subprocess.Popen(
        cmd, start_new_session=True,
        **get_subprocess_kwargs(stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True, encoding="utf-8",
                                errors="replace", env=_child_env()),
    )
    stop_watchdog = threading.Event()

    def _watchdog() -> None:
        while not stop_watchdog.wait(0.2):
            if cancel_event is not None and cancel_event.is_set():
                _terminate_process_tree(proc)
                return

    watcher = threading.Thread(target=_watchdog, daemon=True)
    watcher.start()
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _terminate_process_tree(proc)
            try:
                proc.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                pass
            raise RuntimeError("yt-dlp metadata extraction timed out")
    finally:
        stop_watchdog.set()
        if proc.poll() is None:
            _terminate_process_tree(proc)

    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("Fetch cancelled")
    if proc.returncode != 0:
        tail = (stderr or "").strip().splitlines()[-3:]
        raise RuntimeError("; ".join(tail) or f"yt-dlp exited {proc.returncode}")
    data = json.loads(stdout)
    if not isinstance(data, dict):
        raise ValueError("Unexpected yt-dlp -J output")
    return data


# ---------------------------------------------------------------------------
# Downloads (streaming subprocess)
# ---------------------------------------------------------------------------

def _make_progress_parser(
        progress_cb: Callable[..., None]):
    """Return a parser for yt-dlp ``[download]`` progress lines.

    Handles both the default human-readable output::

        [download]  18.6% of   29.34MiB at    1.34MiB/s ETA 00:17
        [download] 100% of   29.34MiB in 00:00:14 at 2.05MiB/s

    and (defensively) a tagged ``DLPRG<US>...`` line produced by
    ``--progress-template`` on versions that honour it under --quiet.

    ``progress_cb(fraction, speed_bytes_s, eta_seconds, downloaded_bytes,
    total_bytes)``.
    """
    import re

    pct_re = re.compile(r"^\[download\]\s+([\d.]+)% of\s+~?\s*([^\s]+)"
                        r"(?:\s+at\s+([^\s]+))?(?:\s+(?:ETA|in)\s+(\S+))?")

    def _parse_size(text: str) -> float:
        try:
            return float(text)
        except ValueError:
            pass
        units = {"B": 1, "KiB": 1024, "MiB": 1024 ** 2,
                 "GiB": 1024 ** 3, "KB": 1000, "MB": 1000 ** 2,
                 "GB": 1000 ** 3}
        m = re.match(r"^([\d.]+)([A-Za-z]+)$", text)
        if not m:
            return 0.0
        value, unit = m.groups()
        return float(value) * units.get(unit, 1)

    def _parse_speed(text: Optional[str]) -> int:
        if not text:
            return 0
        text = text.rstrip("/s")
        size = _parse_size(text)
        return int(size)

    def _parse_eta(text: Optional[str]) -> int:
        if not text:
            return 0
        try:
            if ":" in text:
                parts = [int(p) for p in text.split(":")]
                while len(parts) < 3:
                    parts.insert(0, 0)
                h, mnt, s = parts
                return h * 3600 + mnt * 60 + s
            return int(float(text))
        except ValueError:
            return 0

    def _num(value: str) -> Optional[float]:
        if value in ("", "NA", "None"):
            return None
        try:
            return float(value)
        except ValueError:
            return None

    def parse(line: str) -> None:
        # Tagged machine-readable form first.
        if line.startswith("DLPRG"):
            parts = line.split(_US)
            if len(parts) >= 6:
                downloaded = _num(parts[1])
                total = _num(parts[2])
                estimate = _num(parts[3])
                speed = _num(parts[4])
                eta = _num(parts[5])
                size = total or estimate or 0.0
                fraction = ((downloaded / size)
                            if (downloaded is not None and size) else 0.0)
                progress_cb(
                    min(max(fraction, 0.0), 1.0),
                    int(speed) if speed else 0,
                    int(eta) if eta else 0,
                    downloaded or 0.0,
                    size,
                )
            return
        # Human-readable fallback.
        m = pct_re.match(line)
        if not m:
            return
        percent = float(m.group(1)) / 100.0
        total = _parse_size(m.group(2))
        speed = _parse_speed(m.group(3))
        eta = _parse_eta(m.group(4))
        downloaded = total * percent
        progress_cb(min(max(percent, 0.0), 1.0), speed, eta,
                    downloaded, total)
    return parse


def download(
    url: str,
    dest_folder: str,
    format_selector: str,
    is_audio: bool = False,
    cookies_file: Optional[str] = None,
    noplaylist: bool = True,
    progress_cb: Optional[Callable[..., None]] = None,
    cancel_event: Optional[threading.Event] = None,
    outtmpl: Optional[str] = None,
) -> tuple[str, Optional[dict]]:
    """Download *url* using the system executable.

    ``progress_cb(fraction, speed_bytes_s, eta_seconds,
    downloaded_bytes, total_bytes)`` is invoked for each progress line.

    Returns ``(final_filepath, info)`` where *info* holds the tagged
    ``ENGI`` fields (title/height/vcodec/ext/format_id) when available.

    Raises :class:`DownloadAborted` when *cancel_event* is set, and
    :class:`RuntimeError` when yt-dlp exits non-zero.
    """
    exe = require_exe()

    # Plain title; no numbering or id suffix.
    outtmpl = outtmpl or os.path.join(
        dest_folder, "%(title)s.%(ext)s")
    prog_tmpl = _US.join([
        "DLPRG",
        "%(progress.downloaded_bytes)s",
        "%(progress.total_bytes)s",
        "%(progress.total_bytes_estimate)s",
        "%(progress.speed)s",
        "%(progress.eta)s",
    ])
    path_tmpl = "after_move:ENGF" + _US + "%(filepath)s"
    info_tmpl = "after_move:" + _US.join([
        "ENGI", "%(title)s", "%(height)s", "%(vcodec)s",
        "%(ext)s", "%(format_id)s",
    ])

    cmd = [
        exe,
        "-f", format_selector,
        "-o", outtmpl,
        "--newline",
        # Download DASH/HLS fragments in parallel; the default of 1
        # leaves a lot of bandwidth unused on fast connections.
        "--concurrent-fragments", "4",
        # --print implies --quiet, which would suppress progress lines;
        # --progress turns them back on in machine-readable template form.
        "--progress",
        # NO --restrict-filenames: it strips all non-ASCII characters,
        # wiping Hindi/Devanagari (and other Unicode) words from titles.
        # Windows/NTFS handles Unicode filenames natively.
        "--windows-filenames",
        "--no-simulate",           # --print alone would skip downloading
        "--print", path_tmpl,
        "--print", info_tmpl,
        "--progress-template", prog_tmpl,
    ]
    cmd += _base_args(cookies_file)
    if noplaylist:
        cmd.append("--no-playlist")
    if is_audio:
        cmd += ["--extract-audio", "--audio-format", "mp3",
                "--audio-quality", "192K"]
    else:
        cmd += ["--merge-output-format", "mp4",
                "--format-sort", "res,+vcodec:avc1"]
    cmd += _maybe_ffmpeg_location()
    cmd.append(url)

    logger.info("engine cmd: %s", subprocess.list2cmdline(cmd))

    proc = subprocess.Popen(
        cmd, start_new_session=True,
        **get_subprocess_kwargs(stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE,
                                text=True, encoding="utf-8",
                                errors="replace", bufsize=1,
                                env=_child_env()),
    )

    lines: queue.Queue = queue.Queue()
    _SENTINEL = object()

    def pump(stream):
        try:
            for line in stream:
                lines.put(("line", line.rstrip("\r\n")))
        finally:
            lines.put((id(stream), _SENTINEL))

    t_out = threading.Thread(target=pump, args=(proc.stdout,), daemon=True)
    t_err = threading.Thread(target=pump, args=(proc.stderr,), daemon=True)
    t_out.start()
    t_err.start()

    parse_progress = _make_progress_parser(progress_cb) if progress_cb else None
    final_path: Optional[str] = None
    info: Optional[dict] = None
    err_tail: list[str] = []
    done_streams = 0
    aborted = False

    try:
        while done_streams < 2:
            try:
                key, item = lines.get(timeout=0.25)
            except queue.Empty:
                if (cancel_event is not None and cancel_event.is_set()
                        and proc.poll() is None):
                    aborted = True
                    _terminate_process_tree(proc)
                continue
            if item is _SENTINEL:
                done_streams += 1
                continue
            if key == "line":
                line = item
                if parse_progress and line.startswith("DLPRG"):
                    parse_progress(line)
                    continue
                if line.startswith("ENGF"):
                    final_path = line.split(_US, 1)[1].strip()
                    continue
                if line.startswith("ENGI"):
                    parts = line.split(_US)
                    if len(parts) >= 6:
                        info = {
                            "title": parts[1],
                            "height": parts[2],
                            "vcodec": parts[3],
                            "ext": parts[4],
                            "format_id": parts[5],
                        }
                    continue
                # Keep the last few stderr-looking lines for error msgs.
                stripped = line.strip()
                if stripped.startswith("[") or "ERROR" in stripped:
                    err_tail.append(stripped)
                    del err_tail[:-4]
    finally:
        if proc.poll() is None:
            _terminate_process_tree(proc)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
        t_out.join(timeout=5)
        t_err.join(timeout=5)

    if aborted or (cancel_event is not None and cancel_event.is_set()):
        raise DownloadAborted("Download cancelled by user")

    rc = proc.returncode
    if rc != 0:
        detail = "; ".join(err_tail[-2:]) or f"yt-dlp exited with code {rc}"
        raise RuntimeError(detail)

    if not final_path or not os.path.isfile(final_path):
        raise RuntimeError(
            "yt-dlp finished but the output file was not found"
            + (f" ({final_path})" if final_path else ""))
    return final_path, info


# ---------------------------------------------------------------------------
# Self-update
# ---------------------------------------------------------------------------

def _tail(text: str, lines: int = 3) -> str:
    parts = [l.strip() for l in (text or "").strip().splitlines() if l.strip()]
    return " | ".join(parts[-lines:])


def update_self(
    log: Optional[Callable[[str], None]] = None,
    timeout: int = 600,
) -> tuple[bool, str]:
    """Update the Homebrew engine used by both Finder and source launches."""
    brew = shutil.which("brew")
    if not brew:
        return False, "Run Start.command to set up Homebrew and yt-dlp."
    if log:
        log("Checking Homebrew for a yt-dlp update...")
    try:
        result = subprocess.run([brew, "upgrade", "yt-dlp"], capture_output=True,
                                text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return False, f"Could not update yt-dlp: {exc}"
    if result.returncode:
        return False, _tail(result.stderr or result.stdout) or "Homebrew update failed."
    invalidate_cache()
    version = get_version()
    if not version:
        return False, "Homebrew finished but yt-dlp could not report its version."
    return True, f"yt-dlp is up to date ({version})."
