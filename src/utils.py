"""
Utility helpers
===============

Pure functions shared by the GUI tabs:

* :func:`is_valid_youtube_url`  - lightweight URL validation.
* :func:`is_playlist_url`       - detect a ``list=`` parameter.
* :func:`format_bytes`          - turn a byte count into ``"1.5 MB"``.
* :func:`format_speed`          - turn bytes/sec into ``"1.5 MB/s"``.
* :func:`format_eta`            - turn seconds into ``"3m 12s"``.
* :func:`sanitize_log_text`     - keep the log widget safe from weird input.
* :func:`truncate_text`         - shorten long strings with an ellipsis.
* :data:`QUALITY_CHOICES`       - shared list of (label, value) quality
  options used by both tabs.

All functions are dependency-free so they can be unit tested in
isolation.
"""

from __future__ import annotations

import os
import re
import tempfile
from urllib.parse import urlparse


# Quality choices shared by both downloader tabs. Each entry is a
# (user-facing label, internal value) pair. The internal value matches
# what :class:`~src.downloader.Downloader` expects.
QUALITY_CHOICES: list[tuple[str, str]] = [
    ("Best available", "best"),
    ("1080p",          "1080p"),
    ("720p",           "720p"),
    ("Audio only (MP3)", "audio"),
]


# Regex covering the common YouTube URL shapes:
#   https://www.youtube.com/watch?v=VIDEO_ID
#   https://youtu.be/VIDEO_ID
#   https://www.youtube.com/playlist?list=PLAYLIST_ID
#   https://www.youtube.com/shorts/VIDEO_ID
#   https://www.youtube.com/live/VIDEO_ID
#   https://music.youtube.com/watch?v=VIDEO_ID
#   https://www.youtube-nocookie.com/embed/VIDEO_ID
_YOUTUBE_URL_RE = re.compile(
    r"^(https?://)?(www\.|m\.|music\.)?"
    r"("
    r"youtube\.com/(watch\?v=|playlist\?list=|shorts/|embed/|live/|clip/)"
    r"|youtu\.be/"
    r"|youtube-nocookie\.com/(embed/|watch\?v=)"
    r")"
    r"[\w\-=&?]+",
    re.IGNORECASE,
)


def is_valid_youtube_url(url: str) -> bool:
    """Return ``True`` if *url* looks like a YouTube link.

    This is a sanity check, not a strict parser - yt-dlp will perform the
    real validation when the download starts.
    """
    if not url or not isinstance(url, str):
        return False
    url = url.strip()
    if not url:
        return False
    return bool(_YOUTUBE_URL_RE.match(url))


def is_playlist_url(url: str) -> bool:
    """Return ``True`` if the URL contains a ``list=`` parameter.

    Uses real query parsing (not a substring check) so a parameter such
    as ``playlist=...`` doesn't produce a false positive.
    """
    if not url:
        return False
    from urllib.parse import parse_qs
    parsed = urlparse(url.strip())
    return bool(parse_qs(parsed.query, keep_blank_values=True).get("list"))


def clean_youtube_url(url: str) -> str:
    """Clean up a YouTube URL by removing unnecessary parameters.

    Strips ``start_radio``, ``pp`` (player parameters), and other
    params that can confuse yt-dlp or cause it to hang on Mix
    playlists. Converts watch?v=...&list=RD... URLs to clean
    playlist URLs for the playlist tab, and clean watch URLs for
    the video tab.

    Examples
    --------
    >>> clean_youtube_url('https://www.youtube.com/watch?v=abc&list=RDabc&start_radio=1&pp=xxx')
    'https://www.youtube.com/watch?v=abc&list=RDabc'
    """
    if not url:
        return url
    url = url.strip()
    parsed = urlparse(url)
    if not parsed.query:
        return url

    # Parse query params and keep only the useful ones.
    from urllib.parse import parse_qs, urlencode
    params = parse_qs(parsed.query, keep_blank_values=True)
    clean_params = {}
    for key in ("v", "list"):
        if key in params:
            clean_params[key] = params[key][0]

    # Rebuild the URL.
    new_query = urlencode(clean_params)
    cleaned = parsed._replace(query=new_query).geturl()
    return cleaned


def format_bytes(num_bytes: float) -> str:
    """Format a byte count with the appropriate binary unit.

    >>> format_bytes(0)
    '0 B'
    >>> format_bytes(1536)
    '1.5 KB'
    >>> format_bytes(1_572_864)
    '1.5 MB'
    """
    if num_bytes is None or num_bytes <= 0:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    size = float(num_bytes)
    for unit in units:
        if size < 1024.0 or unit == units[-1]:
            return f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def format_speed(bytes_per_second: float) -> str:
    """Format a download speed.

    >>> format_speed(0)
    '0 B/s'
    >>> format_speed(1_572_864)
    '1.5 MB/s'
    """
    if not bytes_per_second or bytes_per_second <= 0:
        return "0 B/s"
    return f"{format_bytes(bytes_per_second)}/s"


def format_eta(seconds: float) -> str:
    """Format an ETA in seconds as ``"3m 12s"`` or ``"--:--"``.

    >>> format_eta(0)
    '--:--'
    >>> format_eta(75)
    '1m 15s'
    >>> format_eta(3725)
    '1h 2m'
    """
    if not seconds or seconds <= 0:
        return "--:--"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"


def format_eta_clock(seconds: float) -> str:
    """Format remaining seconds as a proper clock: ``"01:23"`` /
    ``"1:02:03"``. Falls back to ``"--:--"`` when unknown."""
    if seconds is None or seconds <= 0:
        return "--:--"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class SpeedSmoother:
    """Smooth a noisy instantaneous speed into a rolling 3-second average.

    yt-dlp reports speed per progress tick, which jumps around a lot
    (network jitter). This class keeps the last samples inside a
    3-second window and reports their time-weighted mean.

    Thread-safe: :meth:`update` is called from progress callbacks which
    may run on worker threads, while :meth:`value` is read from the UI.
    """

    WINDOW_SECONDS = 3.0

    def __init__(self) -> None:
        import time as _time
        self._time = _time.monotonic
        self._samples: list[tuple[float, float]] = []  # (t, bytes/s)
        self._lock = __import__("threading").Lock()

    def update(self, speed: float, now: float | None = None) -> None:
        """Record an instantaneous speed sample (bytes/second)."""
        t = self._time() if now is None else now
        with self._lock:
            self._samples.append((t, float(speed or 0)))
            cutoff = t - self.WINDOW_SECONDS
            self._samples = [s for s in self._samples if s[0] >= cutoff]

    def value(self) -> float:
        """Return the smoothed average speed (bytes/second)."""
        now = self._time()
        with self._lock:
            cutoff = now - self.WINDOW_SECONDS
            self._samples = [s for s in self._samples if s[0] >= cutoff]
            samples = list(self._samples)
        if not samples:
            return 0.0
        return sum(s for _, s in samples) / len(samples)

    def reset(self) -> None:
        with self._lock:
            self._samples = []


def sanitize_log_text(text: str, max_length: int = 500) -> str:
    """Make a string safe to insert into a log widget.

    - Strips leading/trailing whitespace.
    - Truncates overly long messages so a single log entry cannot blow
      up the widget.
    """
    if not text:
        return ""
    cleaned = str(text).strip()
    if len(cleaned) > max_length:
        cleaned = cleaned[:max_length] + "..."
    return cleaned


def truncate_text(text: str, max_length: int = 60) -> str:
    """Shorten *text* to *max_length* chars, adding an ellipsis if cut.

    Used to keep long video titles from blowing out the playlist UI.
    """
    if not text:
        return ""
    text = str(text)
    if len(text) <= max_length:
        return text
    return text[: max_length - 1].rstrip() + "\u2026"


def is_writable_folder(path: str) -> bool:
    """Return ``True`` if *path* exists and files can be created in it.

    On Windows ``os.access`` can report a folder as writable even when
    ACLs deny writes, so we do a real (temporary) write test instead.
    """
    if not path or not os.path.isdir(path):
        return False
    try:
        with tempfile.NamedTemporaryFile(
                dir=path, prefix=".write_test_", delete=True):
            pass
        return True
    except OSError:
        return False


def default_download_dir() -> str:
    """Prefer the macOS Movies folder for new downloads."""
    home = os.path.expanduser("~")
    for name in ("Movies", "Downloads"):
        candidate = os.path.join(home, name)
        if os.path.isdir(candidate):
            return candidate
    return home


def sanitize_folder_name(name: str, max_length: int = 80) -> str:
    """Make a string safe to use as a folder name.

    Removes characters that are invalid in Windows/Linux/macOS folder
    names (``\\ / : * ? " < > |``) and truncates to *max_length*.
    Falls back to ``"playlist"`` if the result is empty.
    """
    if not name:
        return "playlist"
    # Remove control characters and replace invalid characters with
    # underscores.
    name = "".join(ch for ch in str(name) if ord(ch) >= 32)
    for char in '\\/:*?"<>|':
        name = name.replace(char, "_")
    # Strip leading/trailing whitespace and dots (Windows doesn't allow
    # folder names ending with a dot).
    name = name.strip().rstrip(".")
    # Windows reserves device names (CON, PRN, AUX, NUL, COM1-9, LPT1-9),
    # including when an extension follows.
    reserved = {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
    base = name.split(".", 1)[0].upper()
    if base in reserved:
        name = f"_{name}"
    # Truncate.
    if len(name) > max_length:
        name = name[:max_length].rstrip()
    return name if name else "playlist"


def ensure_subfolder(parent_folder: str, subfolder_name: str) -> str:
    """Append *subfolder_name* to *parent_folder* and create it if missing.

    Returns the full path to the subfolder. If the parent folder doesn't
    exist or isn't writable, raises ``ValueError``.

    Used to organize downloads: videos go to ``<parent>/videos/`` and
    playlists go to ``<parent>/playlist/``.
    """
    if not is_writable_folder(parent_folder):
        raise ValueError(
            f"Folder '{parent_folder}' does not exist or is not writable.")
    subfolder = os.path.join(parent_folder, subfolder_name)
    os.makedirs(subfolder, exist_ok=True)
    return subfolder


def open_folder(path: str) -> None:
    """Open a directory in the platform's file manager."""
    import subprocess

    directory = os.path.abspath(path)
    if not os.path.isdir(directory):
        raise OSError(f"Directory does not exist: {directory}")
    subprocess.Popen(["/usr/bin/open", directory])
