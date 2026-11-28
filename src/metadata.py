"""
Metadata extraction
===================

Wraps yt-dlp's ``extract_info(download=False)`` to fetch structured
metadata about a video or playlist *without* starting a download.

Two public entry points:

* :func:`fetch_video_info`   - returns :class:`VideoInfo`.
* :func:`fetch_playlist_info` - returns :class:`PlaylistInfo`.

The raw yt-dlp format list often has 20+ entries (different containers,
codecs, bitrates). We curate it down to a small, user-friendly list:
"best per resolution" + an "audio only" option. The caller can then
turn the user's choice back into a yt-dlp format selector via
:meth:`FormatChoice.as_selector`.

This module is pure logic - no GUI dependencies - so it can be unit
tested in isolation.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import parse_qs, urlparse

import yt_dlp

from . import ytdlp_engine

logger = logging.getLogger(__name__)


def _extract_info(url: str,
                  cookies_file: Optional[str] = None,
                  flat_playlist: bool = False,
                  cancel_event=None) -> dict:
    """Extract info via the system yt-dlp exe, falling back to the
    bundled Python module when no executable is available.

    Raises whatever the active backend raises (DownloadError or
    RuntimeError) - callers already handle these.
    """
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("Fetch cancelled")
    if ytdlp_engine.find_exe():
        return ytdlp_engine.extract_json(
            url, cookies_file=cookies_file, flat_playlist=flat_playlist,
            cancel_event=cancel_event)
    # Fallback: bundled yt_dlp package (original behaviour). The Python
    # API cannot be cancelled mid-flight, but we still honour a cancel
    # that arrived before/after extraction.
    opts = _base_meta_opts()
    if flat_playlist:
        opts["extract_flat"] = "in_playlist"
    else:
        opts["noplaylist"] = True
    if cookies_file is not None:
        opts["cookiefile"] = cookies_file
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=False)
    if cancel_event is not None and cancel_event.is_set():
        raise RuntimeError("Fetch cancelled")
    if not isinstance(info, dict):
        raise ValueError("Unexpected metadata shape from yt-dlp")
    return info


def _pick_thumbnail(info: dict) -> str:
    """Choose a reasonably sized thumbnail (~320px wide) from metadata."""
    thumbs = info.get("thumbnails") or []
    sized = [t for t in thumbs if t.get("width") and t.get("url")]
    if sized:
        best = min(sized, key=lambda t: abs(int(t.get("width") or 0) - 320))
        return best.get("url") or ""
    return info.get("thumbnail") or ""


def _entry_thumbnail(entry: dict, url: str = "") -> str:
    """Best-effort thumbnail for a flat playlist entry.

    Flat playlist metadata often contains only a tiny thumbnail. When we
    can determine the video id, request YouTube's 320x180 ``mqdefault``
    image directly (small and sharp enough for the playlist rows).
    """
    video_id = entry.get("id")
    if not video_id:
        parsed = urlparse(url or entry.get("url") or "")
        video_id = parse_qs(parsed.query).get("v", [None])[0]
        if not video_id:
            match = re.search(r"(?:youtu\.be/|/shorts/|/live/|/embed/)"
                              r"([\w-]{6,})", parsed.path)
            video_id = match.group(1) if match else None
    if video_id and re.fullmatch(r"[\w-]{6,}", str(video_id)):
        return f"https://i.ytimg.com/vi/{video_id}/mqdefault.jpg"
    thumbs = entry.get("thumbnails") or []
    sized = [t for t in thumbs if t.get("width") and t.get("url")]
    if sized:
        best = min(sized, key=lambda t: abs(int(t.get("width") or 0) - 320))
        return best.get("url") or ""
    return entry.get("thumbnail") or ""


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

AUDIO_QUALITY_LABEL = "MP3 (192 kbps)"


@dataclass(frozen=True)
class FormatChoice:
    """A single curated quality option the user can pick.

    The ``label`` is what the UI shows; ``as_selector()`` returns the
    yt-dlp format string used at download time.
    """

    label: str
    # Internal kind: one of "video_height", "audio", "best".
    kind: str
    # For video formats, the height in pixels (e.g. 1080). None for audio.
    height: Optional[int] = None
    # File extension yt-dlp is likely to produce (for display only).
    ext: str = "mp4"
    # Estimated file size in bytes (video+audio combined), or None if unknown.
    filesize: Optional[int] = None

    @property
    def filesize_label(self) -> str:
        """Human-readable file size like ``"~45 MB"`` or ``""`` if unknown."""
        if not self.filesize or self.filesize <= 0:
            return ""
        size = float(self.filesize)
        for unit in ("B", "KB", "MB", "GB"):
            if size < 1024.0 or unit == "GB":
                return f"~{size:.0f} {unit}" if unit == "B" else f"~{size:.1f} {unit}"
            size /= 1024.0
        return f"~{size:.1f} GB"

    @property
    def display_label(self) -> str:
        """Label with file size for dropdown display, e.g. ``"1080p (~45 MB)"``."""
        if self.is_audio:
            return AUDIO_QUALITY_LABEL
        size = self.filesize_label
        return f"{self.label} ({size})" if size else self.label

    def as_selector(self) -> str:
        """Translate this choice into a yt-dlp format selector string."""
        if self.kind == "best":
            return "bestvideo+bestaudio/best"
        if self.kind == "audio":
            return "bestaudio/best"
        if self.kind == "video_height":
            return (f"bestvideo[height<={self.height}]+bestaudio/"
                    f"best[height<={self.height}]/best")
        # Defensive fallback - should never happen.
        return "best"

    @property
    def is_audio(self) -> bool:
        return self.kind == "audio"


@dataclass(frozen=True)
class VideoInfo:
    """Metadata for a single video."""

    title: str
    duration_seconds: int
    thumbnail_url: str
    uploader: str
    formats: list[FormatChoice] = field(default_factory=list)
    # The original URL, kept so we can pass it back to the downloader.
    url: str = ""
    video_id: str = ""

    @property
    def duration_label(self) -> str:
        """Human-readable duration like ``"3m 45s"``."""
        return _format_duration(self.duration_seconds)


@dataclass(frozen=True)
class PlaylistEntry:
    """One video inside a playlist."""

    index: int          # 1-based position in the playlist
    url: str
    title: str
    duration_seconds: int
    thumbnail_url: str

    @property
    def duration_label(self) -> str:
        return _format_duration(self.duration_seconds)


@dataclass(frozen=True)
class PlaylistInfo:
    """Metadata for a whole playlist."""

    title: str
    total_count: int
    entries: list[PlaylistEntry]
    url: str = ""

    @property
    def total_duration_seconds(self) -> int:
        return sum(e.duration_seconds for e in self.entries)

    @property
    def total_duration_label(self) -> str:
        return _format_duration(self.total_duration_seconds)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def fetch_video_info(
    url: str,
    cookies_file: Optional[str] = None,
    cancel_event=None,
) -> VideoInfo:
    """Fetch metadata for a single video.

    Parameters
    ----------
    url:
        The YouTube video URL.
    cookies_file:
        Optional path to a cookies file in Netscape format. When set,
        yt-dlp reads cookies from this file to bypass YouTube's bot
        detection.
    cancel_event:
        Optional ``threading.Event``. When set, the yt-dlp subprocess is
        terminated.

    Raises
    ------
    yt_dlp.utils.DownloadError
        If the URL is invalid, the video is private/removed, or the
        network is unreachable. The caller is expected to catch this
        and surface a friendly error.
    """
    info = _extract_info(url, cookies_file=cookies_file,
                         flat_playlist=False,
                         cancel_event=cancel_event)

    if not isinstance(info, dict):
        raise ValueError("Unexpected metadata shape from yt-dlp")

    # With noplaylist=True, yt-dlp should never return entries, but
    # check defensively just in case.
    if "entries" in info:
        raise ValueError(
            "This URL is a playlist, not a single video. "
            "Use the Playlist tab."
        )

    return VideoInfo(
        title=info.get("title") or "Untitled video",
        duration_seconds=int(info.get("duration") or 0),
        thumbnail_url=_pick_thumbnail(info),
        uploader=info.get("uploader") or info.get("channel") or "",
        formats=curate_formats(info.get("formats") or []),
        url=url,
        video_id=str(info.get("id") or ""),
    )


def fetch_playlist_info(
    url: str,
    cookies_file: Optional[str] = None,
    cancel_event=None,
) -> PlaylistInfo:
    """Fetch metadata for a playlist.

    Falls back to a single-video :class:`PlaylistInfo` (with one entry)
    if the URL is actually a single video - the caller can detect this
    via ``PlaylistInfo.total_count == 1`` and the entry's URL matching
    the input.

    Parameters
    ----------
    url:
        The YouTube playlist URL.
    cookies_file:
        Optional path to a cookies file in Netscape format. When set,
        yt-dlp reads cookies from this file to bypass YouTube's bot
        detection.
    cancel_event:
        Optional ``threading.Event``; cancels the yt-dlp subprocess.
    """
    info = _extract_info(url, cookies_file=cookies_file,
                         flat_playlist=True,
                         cancel_event=cancel_event)

    if not isinstance(info, dict):
        raise ValueError("Unexpected metadata shape from yt-dlp")

    if "entries" not in info:
        # Single video URL - wrap it in a one-entry playlist.
        entry = PlaylistEntry(
            index=1,
            url=url,
            title=info.get("title") or "Untitled video",
            duration_seconds=int(info.get("duration") or 0),
            thumbnail_url=_pick_thumbnail(info),
        )
        return PlaylistInfo(
            title=entry.title,
            total_count=1,
            entries=[entry],
            url=url,
        )

    raw_entries = [e for e in (info.get("entries") or []) if e]
    entries: list[PlaylistEntry] = []
    for i, e in enumerate(raw_entries, start=1):
        # For flat extraction, the entry URL is in "url" or "id".
        entry_url = e.get("url") or e.get("id") or ""
        # If it's just an ID, prefix the watch URL so it's downloadable.
        if entry_url and not entry_url.startswith("http"):
            entry_url = f"https://www.youtube.com/watch?v={entry_url}"
        entries.append(PlaylistEntry(
            index=i,
            url=entry_url,
            title=e.get("title") or f"Video {i}",
            duration_seconds=int(e.get("duration") or 0),
            thumbnail_url=_entry_thumbnail(e, entry_url),
        ))

    # YouTube reports the total playlist size in "playlist_count".
    # If we got fewer entries than that, it's usually because:
    # 1. The playlist is a YouTube Mix (capped at 100 by YouTube's API)
    # 2. Some videos are private/removed and were filtered out
    # Log a warning so the user knows the discrepancy is from YouTube,
    # not from our code.
    reported_count = info.get("playlist_count")
    if reported_count and reported_count > len(entries):
        import logging
        logging.getLogger(__name__).warning(
            "Playlist has %d videos per YouTube, but only %d were "
            "retrievable. This is usually a YouTube Mix (capped at 100) "
            "or private/removed videos.",
            reported_count, len(entries),
        )

    return PlaylistInfo(
        title=info.get("title") or "Untitled playlist",
        total_count=len(entries),
        entries=entries,
        url=url,
    )


# ---------------------------------------------------------------------------
# Format curation
# ---------------------------------------------------------------------------

def curate_formats(raw_formats: list[dict]) -> list[FormatChoice]:
    """Reduce a raw yt-dlp format list to a small, user-friendly list.

    Strategy:
    - Find the max video height available.
    - Emit one :class:`FormatChoice` per standard resolution that is
      <= max height, from the set {2160, 1440, 1080, 720, 480, 360}.
    - Always emit an "Audio only (MP3)" option.
    - Always emit "Best available" at the top.
    - Include estimated file size for each option.

    The list is sorted highest-quality first.
    """
    if not raw_formats:
        return [FormatChoice(label="Best available", kind="best"),
                FormatChoice(label="Audio only (MP3)", kind="audio",
                             ext="mp3")]

    # Build a lookup: height -> best (largest) video filesize for that height.
    # Also track the best audio-only filesize.
    height_sizes: dict[int, int] = {}
    best_audio_size = 0
    heights = set()

    for fmt in raw_formats:
        vcodec = (fmt.get("vcodec") or "").lower()
        filesize = fmt.get("filesize") or fmt.get("filesize_approx") or 0
        tbr = fmt.get("tbr") or 0

        if vcodec in ("none", ""):
            # Track the largest audio file size.
            if filesize > best_audio_size:
                best_audio_size = filesize
            continue

        h = fmt.get("height")
        if h:
            h = int(h)
            heights.add(h)
            # For each height, keep the largest file size.
            # If filesize is 0, estimate from tbr (total bitrate) and
            # duration if available.
            est_size = filesize
            if est_size == 0 and tbr > 0:
                # tbr is in kbps. We don't have duration here, so we
                # can't estimate. Leave as 0.
                pass
            if h not in height_sizes or est_size > height_sizes[h]:
                height_sizes[h] = est_size

    if not heights:
        return [FormatChoice(label="Audio only (MP3)", kind="audio",
                             ext="mp3",
                             filesize=best_audio_size or None)]

    max_height = max(heights)
    # Only advertise source heights that actually exist. Quality selections
    # are ceilings, but synthetic choices make fallback behavior misleading.
    offered = sorted(heights, reverse=True)

    # "Best available" uses the max height's size.
    best_size = height_sizes.get(max_height, 0)
    if best_audio_size > 0:
        best_size += best_audio_size

    choices: list[FormatChoice] = [
        FormatChoice(label="Best available", kind="best",
                     filesize=best_size or None),
    ]

    for h in offered:
        if h >= 2160:
            label = "4K"
        elif h == 1440:
            label = "1440p"
        elif h == 1080:
            label = "1080p"
        elif h == 720:
            label = "720p"
        elif h == 480:
            label = "480p"
        else:
            label = f"{h}p"

        # Find the closest available height's size.
        size = height_sizes.get(h, 0)
        if size == 0:
            # Try to find the nearest lower height.
            for ah in sorted(height_sizes.keys(), reverse=True):
                if ah <= h:
                    size = height_sizes[ah]
                    break
        # Add audio size for the total estimate.
        total = size + best_audio_size if size else 0

        choices.append(FormatChoice(label=label, kind="video_height",
                                    height=h, ext="mp4",
                                    filesize=total or None))

    choices.append(FormatChoice(label="Audio only (MP3)", kind="audio", ext="mp3"))

    return choices


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

def _base_meta_opts() -> dict:
    """yt-dlp options for metadata-only extraction (no download)."""
    return {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        # Don't write any files - we're just inspecting.
        "noplaylist": False,
        # Don't try to download the actual media bytes.
        "extract_flat": False,
        # Remove the default 100-entry playlist cap so large playlists
        # are fetched in full. 10000 is effectively "all" for any
        # real-world playlist.
        "playlistend": 10000,
        "socket_timeout": 30,
        "retries": 2,
        "extractor_retries": 2,
    }


def _format_duration(seconds: int) -> str:
    """Format a duration as ``"3h 2m 15s"`` or ``"--:--"``.

    >>> _format_duration(0)
    '--:--'
    >>> _format_duration(75)
    '1m 15s'
    >>> _format_duration(3725)
    '1h 2m 5s'
    """
    if not seconds or seconds <= 0:
        return "--:--"
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, secs = divmod(remainder, 60)
    if hours:
        return f"{hours}h {minutes}m {secs}s"
    if minutes:
        return f"{minutes}m {secs}s"
    return f"{secs}s"
