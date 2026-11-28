"""
Downloader module
=================

A thin, thread-safe wrapper around ``yt-dlp``.

The wrapper exposes two main entry points:

* :meth:`Downloader.download_video`   - download a single video.
* :meth:`Downloader.download_playlist` - download every video in a playlist.

Both methods are designed to run inside a worker thread. They communicate
with the GUI thread via a queue of *events* (small dictionaries). The GUI
polls that queue with :meth:`tkinter.Tk.after` and updates the widgets.

Cancellation is cooperative: the GUI sets a :class:`threading.Event` and the
yt-dlp hook raises :class:`DownloadCancelled` to abort the in-flight
download.
"""

from __future__ import annotations

import logging
import os
import queue
import threading
import time
from contextlib import contextmanager, nullcontext
from concurrent.futures import ThreadPoolExecutor, as_completed
from threading import Event
from typing import Any, Callable, Optional

import yt_dlp

from . import ytdlp_engine
from .ytdlp_engine import DownloadAborted, YtDlpNotFoundError

logger = logging.getLogger(__name__)

# Download DASH/HLS fragments in parallel. 4 is a good balance between
# speed and YouTube throttling / server load.
CONCURRENT_FRAGMENTS = 4


# ---------------------------------------------------------------------------
# Public data types
# ---------------------------------------------------------------------------

class DownloadCancelled(Exception):
    """Raised internally to break out of yt-dlp when the user cancels."""


class _SimpleEntry:
    """Lightweight entry object for the engine playlist path.

    Mirrors the ``url`` / ``title`` / ``index`` attribute contract the
    playlist workers expect (normally a metadata.PlaylistEntry).
    """

    def __init__(self, index: int, url: str, title: str) -> None:
        self.index = index
        self.url = url
        self.title = title


class DownloadEvents:
    """String constants for event types pushed onto the UI queue.

    Using a plain class (not an ``Enum``) keeps the JSON-like event dicts
    easy to read in debugger output and log files.
    """

    # A new video started downloading. Payload: {title, index, total}
    VIDEO_START = "video_start"
    # Progress update for the current video. Payload: {progress, speed, eta}
    PROGRESS = "progress"
    # The current video finished. Payload: {title, filepath}
    VIDEO_DONE = "video_done"
    # A single video in a playlist failed but we are continuing.
    # Payload: {title, error}
    VIDEO_SKIPPED = "video_skipped"
    # Whole job finished successfully. Payload: {}
    FINISHED = "finished"
    # Whole job aborted by the user. Payload: {}
    CANCELLED = "cancelled"
    # Whole job failed hard. Payload: {error}
    ERROR = "error"
    # Playlist metadata extracted. Payload: {count}
    PLAYLIST_INFO = "playlist_info"
    # Conversion phase started. Payload: {title, input_path}
    CONVERSION_START = "conversion_start"
    CONVERSION_WAITING = "conversion_waiting"
    CONVERSION_RELEASED = "conversion_released"
    # Conversion progress. Payload: {progress, info}
    CONVERSION_PROGRESS = "conversion_progress"
    # Conversion finished. Payload: {title, output_path}
    CONVERSION_DONE = "conversion_done"
    # Conversion was skipped (file already Premiere-ready).
    # Payload: {title, reason}
    CONVERSION_SKIPPED = "conversion_skipped"
    # Conversion failed but the original download is kept.
    # Payload: {title, error, url}
    CONVERSION_FAILED = "conversion_failed"
    # All downloads finished (download thread done). Payload: {count}
    ALL_DOWNLOADED = "all_downloaded"


# ---------------------------------------------------------------------------
# The downloader
# ---------------------------------------------------------------------------

class Downloader:
    """Wrap yt-dlp with progress hooks, cancellation, and event reporting.

    Parameters
    ----------
    event_callback:
        A callable that receives a single ``dict`` describing the event.
        It is always invoked from the *worker* thread, so the GUI side
        must not touch widgets directly - it should push the event onto a
        ``queue.Queue`` and poll it from the main thread.
    """

    def __init__(
        self,
        event_callback: Callable[[dict[str, Any]], None],
        cookies_file: Optional[str] = None,
        output_formats: tuple[str, ...] = (),
        source_label: Optional[str] = None,
        schedule_conversion: bool = False,
    ) -> None:
        """Create a downloader.

        Parameters
        ----------
        event_callback:
            Callable that receives a single ``dict`` describing each
            event. Always invoked from the worker thread - the GUI side
            should push onto a queue and poll from the main thread.
        cookies_file:
            Optional path to a cookies file in Netscape format (a .txt
            file exportable via browser extensions like "Get cookies.txt
            LOCALLY"). When set, yt-dlp reads cookies from this file to
            bypass YouTube's bot detection. ``None`` means no cookies
            (default).
        """
        self._callback = event_callback
        self._output_formats = output_formats
        self._source_label = source_label
        self._schedule_conversion = schedule_conversion
        # Cancel flag. The GUI sets it; yt-dlp's hook reads it.
        self._cancel_event: Event = Event()
        # Path to a cookies file, or None.
        self._cookies_file = cookies_file
        # Throttle progress events to ~10/sec (see _should_emit_progress).
        self._last_progress_emit = 0.0
        # Parallel-download bookkeeping (playlist mode).
        self._parallel_lock = threading.Lock()
        self._parallel_total = 0
        self._parallel_fractions: dict[int, float] = {}
        self._parallel_active = 1

    # ------------------------------------------------------------------
    # Filename templates
    # ------------------------------------------------------------------

    @staticmethod
    def _single_outtmpl(dest_folder: str) -> str:
        """Output template for single videos (plain title)."""
        return os.path.join(dest_folder, "%(title)s.%(ext)s")

    @staticmethod
    def _playlist_outtmpl(dest_folder: str, sequence: int = 0) -> str:
        """Output template for playlist entries (plain title, no numbering)."""
        return os.path.join(dest_folder, "%(title)s.%(ext)s")

    def _job_outtmpl(self, dest_folder: str) -> str:
        if self._source_label is None:
            return self._single_outtmpl(dest_folder)
        return os.path.join(
            dest_folder, f"%(title)s [%(id)s - {self._source_label}].%(ext)s")

    def _should_emit_progress(self, fraction: float) -> bool:
        """Return True if a progress event should be sent to the UI.

        yt-dlp can emit dozens of progress updates per second; updating
        Tk labels that often wastes CPU and makes the window sluggish.
        Always emit completion.
        """
        now = time.monotonic()
        if fraction >= 1.0 or now - self._last_progress_emit >= 0.1:
            self._last_progress_emit = now
            return True
        return False

    # ------------------------------------------------------------------
    # Parallel playlist downloads
    # ------------------------------------------------------------------

    def _begin_parallel(self, total: int, active: int) -> None:
        """Reset aggregate progress tracking for a parallel batch."""
        with self._parallel_lock:
            self._parallel_total = max(0, total)
            self._parallel_fractions = {i: 0.0 for i in range(1, total + 1)}
            self._parallel_active = max(1, active)
        self._last_progress_emit = 0.0

    def _run_entries(self, entries: list, parallel: int, task) -> None:
        """Run ``task(sequence, entry)`` sequentially or with N workers."""
        parallel = max(1, min(int(parallel), 16))
        if parallel <= 1 or len(entries) <= 1:
            for sequence, entry in enumerate(entries, start=1):
                task(sequence, entry)
            return
        workers = min(parallel, len(entries))
        with ThreadPoolExecutor(max_workers=workers,
                                thread_name_prefix="ytdl") as executor:
            futures = [executor.submit(task, sequence, entry)
                       for sequence, entry in enumerate(entries, start=1)]
            for future in as_completed(futures):
                try:
                    future.result()
                except Exception:  # noqa: BLE001 — task reports its own errors
                    logger.debug("Parallel download task failed", exc_info=True)

    def _parallel_progress(self, sequence: int, fraction: float, speed: int,
                           eta: int, downloaded: float, total_bytes: float) -> None:
        """Aggregate one video's progress into a single PROGRESS event."""
        with self._parallel_lock:
            self._parallel_fractions[sequence] = fraction
            if self._parallel_total > 0:
                aggregate = (sum(self._parallel_fractions.values())
                             / self._parallel_total)
            else:
                aggregate = fraction
            active = self._parallel_active
        if not self._should_emit_progress(aggregate):
            return
        self._emit(DownloadEvents.PROGRESS,
                   progress=aggregate,
                   speed=speed,
                   eta=eta,
                   downloaded_bytes=downloaded,
                   total_bytes=total_bytes,
                   parallel=True,
                   active=active)

    def _make_engine_progress_cb(self, sequence: int):
        """Per-video progress callback for the system yt-dlp engine."""
        def callback(fraction: float, speed: int, eta: int,
                     downloaded: float = 0.0, total_bytes: float = 0.0) -> None:
            if self.cancelled:
                raise DownloadAborted()
            self._parallel_progress(sequence, fraction, speed, eta,
                                    downloaded, total_bytes)
        return callback

    def _make_bundled_hook(self, sequence: int):
        """Per-video progress hook for the bundled yt_dlp module."""
        def hook(data: dict) -> None:
            if self.cancelled:
                raise DownloadCancelled()
            if data.get("status") != "downloading":
                return
            total = data.get("total_bytes") or data.get("total_bytes_estimate")
            downloaded = data.get("downloaded_bytes", 0) or 0
            fraction = min(downloaded / total, 1.0) if total else 0.0
            self._parallel_progress(
                sequence, fraction, data.get("speed") or 0,
                data.get("eta") or 0, downloaded, total or 0)
        return hook

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def cancel(self) -> None:
        """Request that the current download stop as soon as possible."""
        self._cancel_event.set()

    @property
    def cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def download_video(self, url: str, dest_folder: str, quality: str) -> None:
        """Download a single video.

        Parameters
        ----------
        url:
            The YouTube video URL.
        dest_folder:
            Folder where the downloaded file should be saved.
        quality:
            One of ``"best"``, ``"1080p"``, ``"720p"``, ``"audio"``.
        """
        try:
            # System-exe path (preferred; updatable independently).
            if ytdlp_engine.find_exe():
                self._engine_download(
                    url, dest_folder,
                    format_selector=self._format_selector(quality),
                    is_audio=(quality == "audio"),
                    outtmpl=self._job_outtmpl(dest_folder))
                return
            ydl_opts = self._base_opts(
                dest_folder, quality,
                outtmpl=self._job_outtmpl(dest_folder))
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                # ``extract_info`` lets us grab the title for the UI before
                # the actual download starts.
                info = ydl.extract_info(url, download=True)
                title = info.get("title", "video") if isinstance(info, dict) else "video"
                filepath = (self._resolve_downloaded_filepath(info)
                            if isinstance(info, dict) else None)
                self._emit(DownloadEvents.VIDEO_DONE,
                           title=title,
                           filepath=filepath or dest_folder)
            self._emit(DownloadEvents.FINISHED)
        except DownloadCancelled:
            self._emit(DownloadEvents.CANCELLED)
        except Exception as exc:  # noqa: BLE001 - surface any error to the UI
            logger.exception("Video download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def download_video_with_format(
        self,
        url: str,
        dest_folder: str,
        format_selector: str,
        is_audio: bool = False,
    ) -> None:
        """Download a single video using an explicit yt-dlp format selector.

        This is the fetch-first variant of :meth:`download_video`. The
        caller has already inspected the available formats (via
        :mod:`src.metadata`) and picked one; we just run the download
        with that selector.

        Parameters
        ----------
        url:
            The YouTube video URL.
        dest_folder:
            Folder where the downloaded file should be saved.
        format_selector:
            A yt-dlp format string, e.g. ``"bestvideo[height<=1080]+bestaudio/best"``.
        is_audio:
            If True, attach the MP3 postprocessor so the output is a
            real ``.mp3`` file.
        """
        try:
            # System-exe path (preferred; updatable independently).
            if ytdlp_engine.find_exe():
                self._engine_download(
                    url, dest_folder, format_selector=format_selector,
                    is_audio=is_audio,
                    outtmpl=self._job_outtmpl(dest_folder))
                return
            ydl_opts = self._base_opts_with_format(
                dest_folder, format_selector, is_audio,
                outtmpl=self._job_outtmpl(dest_folder))
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = (info.get("title", "video")
                         if isinstance(info, dict) else "video")
                filepath = (self._resolve_downloaded_filepath(info)
                            if isinstance(info, dict) else None)
                self._emit(DownloadEvents.VIDEO_DONE,
                           title=title, filepath=filepath or dest_folder)
            self._emit(DownloadEvents.FINISHED)
        except DownloadCancelled:
            self._emit(DownloadEvents.CANCELLED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Video download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def download_video_premiere_ready(
        self,
        url: str,
        dest_folder: str,
        height: Optional[int],
        is_audio: bool = False,
        preset=None,
        delete_original: bool = False,
        convert_to_3gp: bool = False,
    ) -> None:
        """Download a single video and convert it for offline use.

        Without ``convert_to_3gp``, uses
        :func:`src.converter.build_premiere_format_selector` to prefer
        H.264 MP4 at all resolutions. For ≤1080p, this almost always
        succeeds and no conversion is needed. For >1080p, the best
        available format might be VP9/AV1, in which case we run FFmpeg to
        transcode to H.264 MP4 after the download completes.

        With ``convert_to_3gp``, the source is capped at 480p and the
        result is always converted to the 3GP2 phone profile (.3g2).

        Emits these events:
        - PROGRESS during download
        - VIDEO_DONE when the download completes
        - CONVERSION_START / CONVERSION_PROGRESS / CONVERSION_DONE if
          conversion is needed
        - CONVERSION_SKIPPED if the file is already Premiere-ready
        - CONVERSION_FAILED if FFmpeg fails (the original is kept)
        - FINISHED when everything is done

        Parameters
        ----------
        url:
            The YouTube video URL.
        dest_folder:
            Folder where the file should be saved.
        height:
            The target video height (e.g. 1080, 2160). ``None`` means
            "best available".
        is_audio:
            If True, select an audio-only source and produce an MP3.
        """
        from .converter import (
            build_premiere_format_selector,
            mobile_conversion_available,
        )

        try:
            self._validate_exports()
            if convert_to_3gp and is_audio:
                raise ValueError("3GP conversion cannot be combined with audio-only downloads")
            if convert_to_3gp and not mobile_conversion_available():
                raise RuntimeError(
                    "Configured FFmpeg lacks the MPEG-4 and libopencore_amrnb "
                    "encoders required for 3GP conversion")
            # Build the format selector. For audio-only, use a simple
            # "bestaudio" selector — we don't need video at all. For
            # 3GP, cap the source at 480p (the output is QVGA 320x240,
            # so anything above 480p is wasted bandwidth). For normal
            # video, use the smart premiere-ready selector.
            if is_audio:
                format_selector = "bestaudio/best"
            elif convert_to_3gp or self._output_formats in (("3gp",), ("3g2",)):
                format_selector = (
                    "bestvideo[height<=480]+bestaudio/"
                    "best[height<=480]")
            else:
                format_selector = build_premiere_format_selector(height)

            # Audio exports use the same conversion lane as video exports.
            # Legacy callers without output formats still extract in yt-dlp.
            extract_mp3 = is_audio and not self._output_formats
            # System-exe path (preferred; updatable independently).
            if ytdlp_engine.find_exe():
                self._engine_download_premiere(
                    url, dest_folder, format_selector=format_selector,
                    is_audio=extract_mp3, height=height, preset=preset,
                    delete_original=delete_original,
                    convert_to_3gp=convert_to_3gp,
                    outtmpl=self._job_outtmpl(dest_folder))
                return

            ydl_opts = self._base_opts_with_format(
                dest_folder, format_selector, extract_mp3,
                outtmpl=self._job_outtmpl(dest_folder))

            downloaded_filepath = None
            title = "video"

            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=True)
                if isinstance(info, dict):
                    title = info.get("title", "video")
                    downloaded_filepath = self._resolve_downloaded_filepath(info)

                    # Log what yt-dlp actually picked so the user can
                    # verify they got the expected resolution.
                    actual_height = info.get("height", 0) or 0
                    actual_vcodec = info.get("vcodec", "unknown")
                    actual_ext = info.get("ext", "unknown")
                    actual_fmt = info.get("format_id", "unknown")
                    target_label = f"{height}p" if height else "best"
                    self._emit("download_info",
                               title=title,
                               target=target_label,
                               actual=f"{actual_height}p",
                               codec=actual_vcodec,
                               ext=actual_ext,
                               format_id=actual_fmt)

            if not downloaded_filepath or not os.path.isfile(downloaded_filepath):
                raise RuntimeError("yt-dlp completed without a final output file")
            self._emit(DownloadEvents.VIDEO_DONE,
                       title=title, filepath=downloaded_filepath)
            if extract_mp3:
                self._emit(DownloadEvents.CONVERSION_SKIPPED,
                           title=title, reason="Audio only (MP3)")
                self._emit(DownloadEvents.FINISHED)
                return

            self._convert_download(downloaded_filepath, title, url, preset,
                                   delete_original, convert_to_3gp)
            self._emit(DownloadEvents.FINISHED)
        except DownloadCancelled:
            self._emit(DownloadEvents.CANCELLED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Video download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def _make_conversion_callback(self):
        """Return a progress callback that emits CONVERSION_PROGRESS events."""
        def callback(progress: float, speed: str, info: str) -> None:
            self._emit(DownloadEvents.CONVERSION_PROGRESS,
                       progress=progress, info=info)
        return callback

    # ------------------------------------------------------------------
    # System-exe (subprocess) engine plumbing
    # ------------------------------------------------------------------

    def _engine_progress_hook(self, fraction: float, speed: int,
                              eta: int, downloaded_bytes: float = 0.0,
                              total_bytes: float = 0.0) -> None:
        """Bridge engine progress into the same PROGRESS events the
        bundled-module hook emits (including cancel support)."""
        if self.cancelled:
            raise DownloadAborted()
        if not self._should_emit_progress(fraction):
            return
        self._emit(DownloadEvents.PROGRESS,
                   progress=fraction,
                   speed=speed,
                   eta=eta,
                   downloaded_bytes=downloaded_bytes,
                   total_bytes=total_bytes)

    def _engine_download(self, url: str, dest_folder: str,
                         format_selector: str, is_audio: bool = False,
                         noplaylist: bool = True,
                         outtmpl: Optional[str] = None) -> None:
        """Run a download through :mod:`ytdlp_engine`, emitting the same
        event sequence as the bundled-module methods.

        Raises DownloadAborted on cancel; other errors are surfaced as
        ERROR events. Returns normally after FINISHED.
        """
        try:
            filepath, info = ytdlp_engine.download(
                url, dest_folder, format_selector,
                is_audio=is_audio,
                cookies_file=self._cookies_file,
                noplaylist=noplaylist,
                progress_cb=self._engine_progress_hook,
                cancel_event=self._cancel_event,
                outtmpl=outtmpl)
        except DownloadAborted:
            self._emit(DownloadEvents.CANCELLED)
            return
        except YtDlpNotFoundError as exc:
            self._emit(DownloadEvents.ERROR, error=str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - surface any error to UI
            logger.exception("Engine download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))
            return

        title = (info or {}).get("title") or "video"
        height = (info or {}).get("height")
        vcodec = (info or {}).get("vcodec")
        ext = (info or {}).get("ext")
        fmt_id = (info or {}).get("format_id")
        target = f"{height}p" if height else "best"
        self._emit("download_info", title=title, target=target,
                   actual=f"{height}p" if height else "?p",
                   codec=vcodec or "unknown",
                   ext=ext or "unknown", format_id=fmt_id or "unknown")
        self._emit(DownloadEvents.VIDEO_DONE, title=title,
                   filepath=filepath)
        self._emit(DownloadEvents.FINISHED)

    def _engine_download_premiere(self, url: str, dest_folder: str,
                                  format_selector: str, is_audio: bool,
                                  height: Optional[int], preset=None,
                                  delete_original: bool = False,
                                  convert_to_3gp: bool = False,
                                  outtmpl: Optional[str] = None) -> None:
        """Engine variant of :meth:`download_video_premiere_ready`."""
        try:
            filepath, info = ytdlp_engine.download(
                url, dest_folder, format_selector,
                is_audio=is_audio,
                cookies_file=self._cookies_file,
                noplaylist=True,
                progress_cb=self._engine_progress_hook,
                cancel_event=self._cancel_event,
                outtmpl=outtmpl)
        except DownloadAborted:
            self._emit(DownloadEvents.CANCELLED)
            return
        except YtDlpNotFoundError as exc:
            self._emit(DownloadEvents.ERROR, error=str(exc))
            return
        except Exception as exc:  # noqa: BLE001
            logger.exception("Engine download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))
            return

        title = (info or {}).get("title") or "video"
        got_height = (info or {}).get("height")
        self._emit("download_info", title=title,
                   target=f"{height}p" if height else "best",
                   actual=f"{got_height}p" if got_height else "?p",
                   codec=(info or {}).get("vcodec") or "unknown",
                   ext=(info or {}).get("ext") or "unknown",
                   format_id=(info or {}).get("format_id") or "unknown")
        self._emit(DownloadEvents.VIDEO_DONE, title=title,
                   filepath=filepath)

        if is_audio:
            self._emit(DownloadEvents.CONVERSION_SKIPPED,
                       title=title, reason="Audio only (MP3)")
            self._emit(DownloadEvents.FINISHED)
            return

        try:
            self._convert_download(filepath, title, url, preset,
                                   delete_original, convert_to_3gp)
        except DownloadCancelled:
            self._emit(DownloadEvents.CANCELLED)
        else:
            self._emit(DownloadEvents.FINISHED)

    def _validate_exports(self):
        from .exports import validate_formats
        validate_formats(self._output_formats)

    @contextmanager
    def _conversion_slot(self, lane: str, *, title: str, filepath: str):
        ready = Event()
        self._emit(DownloadEvents.CONVERSION_WAITING, lane=lane, ready=ready)
        while not self.cancelled and not ready.wait(0.1):
            pass
        try:
            if self.cancelled:
                raise DownloadCancelled()
            self._emit(DownloadEvents.CONVERSION_START, title=title, input_path=filepath,
                       encoder="NVIDIA GPU" if lane == "GPU" else "CPU")
            yield
        finally:
            self._emit(DownloadEvents.CONVERSION_RELEASED, lane=lane)

    def _convert_download(self, filepath, title, url, preset, delete_original,
                          convert_to_3gp, index=0):
        from .converter import convert_to_premiere_format, file_needs_conversion, is_premiere_mp4
        from .exports import export_outputs

        try:
            if self.cancelled:
                raise DownloadCancelled()
            if not filepath or not os.path.isfile(filepath):
                raise RuntimeError("Final downloaded file was not found")
            if not (self._output_formats or convert_to_3gp
                    or file_needs_conversion(filepath)):
                self._emit(DownloadEvents.CONVERSION_SKIPPED,
                           title=title, reason="Already compatible")
                return
            compatible = "mp4" in self._output_formats and is_premiere_mp4(filepath)
            if self._output_formats == ("mp4",) and compatible:
                self._emit(DownloadEvents.CONVERSION_SKIPPED, title=title,
                           reason="Already Premiere-compatible")
                return
            if not self._schedule_conversion:
                self._emit(DownloadEvents.CONVERSION_START, title=title, input_path=filepath,
                           encoder=" · ".join(ext.upper() for ext in self._output_formats)
                           if self._output_formats else ("3G2" if convert_to_3gp else "H.264"))
            if self._output_formats:
                def conversion_slot(lane):
                    return self._conversion_slot(lane, title=title, filepath=filepath)

                outputs = export_outputs(filepath, self._output_formats, preset,
                                         delete_original, self._make_conversion_callback(),
                                         self._cancel_event, source_compatible=compatible,
                                         conversion_slot=conversion_slot if self._schedule_conversion
                                         else nullcontext)
            else:
                outputs = [convert_to_premiere_format(
                    filepath, self._make_conversion_callback(), self._cancel_event,
                    preset, delete_original, convert_to_3gp)]
            self._emit(DownloadEvents.CONVERSION_DONE, title=title,
                       output_path=outputs[0], output_paths=outputs)
        except Exception as exc:
            if self.cancelled or isinstance(exc, DownloadCancelled):
                raise DownloadCancelled() from exc
            logger.exception("Conversion failed for %s", title)
            self._emit(DownloadEvents.CONVERSION_FAILED, title=title,
                       error=str(exc), url=url, index=index)

    def _engine_playlist_worker(self, entries: list, dest_folder: str,
                                format_selector: str, is_audio: bool,
                                on_item_done=None,
                                parallel: int = 1) -> None:
        """Engine downloads for playlist entries (sequential or parallel).

        Emits per-video events; *on_item_done* is invoked with the
        downloaded filepath + entry dict for post-processing hooks.
        """
        total = len(entries)
        self._emit(DownloadEvents.PLAYLIST_INFO, count=total)
        if parallel > 1:
            self._begin_parallel(total, parallel)

        def task(sequence: int, entry) -> None:
            if self.cancelled:
                return
            title = getattr(entry, "title", "video")
            index = getattr(entry, "index", 0)
            video_url = getattr(entry, "url", "")
            self._emit(DownloadEvents.VIDEO_START, title=title,
                       index=sequence, total=total,
                       playlist_index=index)
            try:
                progress_cb = (self._make_engine_progress_cb(sequence)
                               if parallel > 1 else self._engine_progress_hook)
                filepath, info = ytdlp_engine.download(
                    video_url, dest_folder, format_selector,
                    is_audio=is_audio,
                    cookies_file=self._cookies_file,
                    noplaylist=True,
                    progress_cb=progress_cb,
                    cancel_event=self._cancel_event,
                    outtmpl=self._job_outtmpl(dest_folder))
                got_height = (info or {}).get("height")
                self._emit("download_info", title=title,
                           target=format_selector,
                           actual=(f"{got_height}p" if got_height else "?p"),
                           codec=(info or {}).get("vcodec") or "unknown",
                           ext=(info or {}).get("ext") or "unknown")
                self._emit(DownloadEvents.VIDEO_DONE, title=title,
                           filepath=filepath)
                if on_item_done:
                    on_item_done(filepath, title, video_url, index)
            except DownloadAborted:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Skipping video %d: %s", index, exc)
                self._emit(DownloadEvents.VIDEO_SKIPPED, title=title,
                           error=str(exc), url=video_url, index=index)

        self._run_entries(entries, parallel, task)
        if not self.cancelled:
            self._emit(DownloadEvents.ALL_DOWNLOADED, count=total)

    def _engine_playlist_simple(self, entries: list, dest_folder: str,
                                format_selector: str,
                                is_audio: bool,
                                parallel: int = 1) -> None:
        """Engine variant of :meth:`download_playlist_with_selection`."""
        try:
            self._engine_playlist_worker(
                entries, dest_folder, format_selector, is_audio,
                parallel=parallel)
            if self.cancelled:
                self._emit(DownloadEvents.CANCELLED)
            else:
                self._emit(DownloadEvents.FINISHED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Playlist download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def _engine_playlist_premiere(self, entries: list, dest_folder: str,
                                  format_selector: str, is_audio: bool,
                                  preset=None, delete_original: bool = False,
                                  convert_to_3gp: bool = False,
                                  parallel: int = 1) -> None:
        """Engine variant of :meth:`download_playlist_premiere_ready`.

        Keeps the producer/consumer overlap: downloads run in one
        thread, conversions in another, joined at the end.
        """
        from .converter import (
            mobile_conversion_available,
        )

        try:
            self._validate_exports()
            if convert_to_3gp and is_audio:
                raise ValueError("3GP conversion cannot be combined with audio-only downloads")
            if convert_to_3gp and not mobile_conversion_available():
                raise RuntimeError(
                    "Configured FFmpeg lacks the MPEG-4 and libopencore_amrnb "
                    "encoders required for 3GP conversion")

            conversion_queue: queue.Queue = queue.Queue()
            all_downloaded = threading.Event()

            def on_item_done(filepath, title, video_url, index):
                if is_audio:
                    self._emit(DownloadEvents.CONVERSION_SKIPPED,
                               title=title, reason="Audio only (MP3)")
                else:
                    conversion_queue.put({"filepath": filepath,
                                          "title": title,
                                          "url": video_url,
                                          "index": index})

            dl_thread = threading.Thread(
                target=self._engine_playlist_worker,
                args=(entries, dest_folder, format_selector, is_audio),
                kwargs={"on_item_done": on_item_done, "parallel": parallel},
                daemon=True)

            def convert_worker():
                while True:
                    if self.cancelled:
                        return
                    try:
                        item = conversion_queue.get(timeout=1)
                    except queue.Empty:
                        if all_downloaded.is_set():
                            break
                        continue
                    fp = item["filepath"]
                    title = item["title"]
                    try:
                        self._convert_download(fp, title, item["url"], preset,
                                               delete_original, convert_to_3gp,
                                               item["index"])
                    except DownloadCancelled:
                        return

            cv_thread = threading.Thread(target=convert_worker,
                                         daemon=True)
            dl_thread.start()
            cv_thread.start()
            dl_thread.join()
            all_downloaded.set()
            cv_thread.join()

            if self.cancelled:
                self._emit(DownloadEvents.CANCELLED)
            else:
                self._emit(DownloadEvents.FINISHED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Playlist download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def download_playlist(self, url: str, dest_folder: str, quality: str) -> None:
        """Download every video in a playlist, skipping unavailable ones."""
        try:
            # System-exe path: flat-extract via engine JSON, then reuse the
            # curated-selection machinery for per-video downloads.
            if ytdlp_engine.find_exe():
                data = ytdlp_engine.extract_json(
                    url, cookies_file=self._cookies_file,
                    flat_playlist=True)
                if "entries" not in data:
                    self.download_video(url, dest_folder, quality)
                    return
                entries = []
                for i, e in enumerate([x for x in data["entries"] if x],
                                      start=1):
                    entry_url = e.get("url") or e.get("id") or ""
                    if entry_url and not entry_url.startswith("http"):
                        entry_url = f"https://www.youtube.com/watch?v={entry_url}"
                    entries.append(_SimpleEntry(
                        index=i, url=entry_url,
                        title=e.get("title") or f"Video {i}"))
                self._engine_playlist_simple(
                    entries, dest_folder,
                    format_selector=self._format_selector(quality),
                    is_audio=(quality == "audio"))
                return

            ydl_opts = self._base_opts(dest_folder, quality)
            # Tell yt-dlp to flat-extract first so we can count entries and
            # report progress per video. Then download each one individually
            # so a single failure cannot abort the whole run.
            ydl_opts["extract_flat"] = True
            with yt_dlp.YoutubeDL(ydl_opts) as ydl:
                info = ydl.extract_info(url, download=False)

            if not isinstance(info, dict) or "entries" not in info:
                # The URL was actually a single video, not a playlist.
                # Fall back to the single-video path.
                self.download_video(url, dest_folder, quality)
                return

            entries = [e for e in info["entries"] if e]
            total = len(entries)
            self._emit(DownloadEvents.PLAYLIST_INFO, count=total)

            for index, entry in enumerate(entries, start=1):
                if self.cancelled:
                    self._emit(DownloadEvents.CANCELLED)
                    return

                video_url = entry.get("url") or entry.get("id")
                title = entry.get("title") or f"Video {index}"
                self._emit(DownloadEvents.VIDEO_START,
                           title=title, index=index, total=total)

                try:
                    per_video_opts = self._base_opts(
                        dest_folder, quality,
                        outtmpl=self._playlist_outtmpl(dest_folder, index))
                    with yt_dlp.YoutubeDL(per_video_opts) as ydl:
                        info = ydl.extract_info(video_url, download=True)
                    filepath = (self._resolve_downloaded_filepath(info)
                                if isinstance(info, dict) else None)
                    self._emit(DownloadEvents.VIDEO_DONE,
                               title=title, filepath=filepath or dest_folder)
                except DownloadCancelled:
                    self._emit(DownloadEvents.CANCELLED)
                    return
                except Exception as exc:  # noqa: BLE001
                    # A single bad video should not kill the whole playlist.
                    logger.warning("Skipping video %d: %s", index, exc)
                    self._emit(DownloadEvents.VIDEO_SKIPPED,
                               title=title, error=str(exc))

            self._emit(DownloadEvents.FINISHED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Playlist download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def download_playlist_with_selection(
        self,
        entries: list,
        dest_folder: str,
        format_selector: str,
        is_audio: bool = False,
        parallel: int = 1,
    ) -> None:
        """Download a curated list of playlist entries.

        This is the fetch-first variant of :meth:`download_playlist`.
        The caller has already fetched the playlist metadata (via
        :mod:`src.metadata`) and filtered it down to the entries the
        user wants.

        ``parallel`` > 1 downloads that many videos at once.
        """
        # System-exe path (preferred; updatable independently).
        if ytdlp_engine.find_exe():
            self._engine_playlist_simple(
                entries, dest_folder, format_selector, is_audio,
                parallel=parallel)
            return
        try:
            total = len(entries)
            if total == 0:
                self._emit(DownloadEvents.FINISHED)
                return
            self._emit(DownloadEvents.PLAYLIST_INFO, count=total)
            if parallel > 1:
                self._begin_parallel(total, parallel)

            def task(sequence: int, entry) -> None:
                if self.cancelled:
                    return
                title = getattr(entry, "title", "video")
                index = getattr(entry, "index", 0)
                video_url = getattr(entry, "url", "")
                self._emit(DownloadEvents.VIDEO_START,
                           title=title, index=sequence, total=total)
                try:
                    per_video_opts = self._base_opts_with_format(
                        dest_folder, format_selector, is_audio,
                        outtmpl=self._job_outtmpl(dest_folder))
                    if parallel > 1:
                        per_video_opts["progress_hooks"] = [
                            self._make_bundled_hook(sequence)]
                    with yt_dlp.YoutubeDL(per_video_opts) as ydl:
                        info = ydl.extract_info(video_url, download=True)
                    filepath = (self._resolve_downloaded_filepath(info)
                                if isinstance(info, dict) else None)
                    self._emit(DownloadEvents.VIDEO_DONE,
                               title=title, filepath=filepath or dest_folder)
                except DownloadCancelled:
                    return
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Skipping video %d: %s", index, exc)
                    self._emit(DownloadEvents.VIDEO_SKIPPED,
                               title=title, error=str(exc),
                               url=video_url, index=index)

            self._run_entries(entries, parallel, task)
            if self.cancelled:
                self._emit(DownloadEvents.CANCELLED)
            else:
                self._emit(DownloadEvents.FINISHED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Playlist download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def download_playlist_premiere_ready(
        self,
        entries: list,
        dest_folder: str,
        height: Optional[int],
        is_audio: bool = False,
        preset=None,
        delete_original: bool = False,
        convert_to_3gp: bool = False,
        parallel: int = 1,
    ) -> None:
        """Download selected playlist entries with parallel conversion.

        Downloads run sequentially by default, or ``parallel`` videos at
        once. A separate conversion thread consumes finished files while
        downloads continue, so conversion overlaps the network.
        """
        # System-exe path (preferred; updatable independently).
        if ytdlp_engine.find_exe():
            if is_audio:
                selector = "bestaudio/best"
            elif convert_to_3gp or self._output_formats in (("3gp",), ("3g2",)):
                selector = "bestvideo[height<=480]+bestaudio/best[height<=480]"
            else:
                from .converter import build_premiere_format_selector
                selector = build_premiere_format_selector(height)
            self._engine_playlist_premiere(
                entries, dest_folder, selector, is_audio,
                preset=preset, delete_original=delete_original,
                convert_to_3gp=convert_to_3gp, parallel=parallel)
            return

        from .converter import (
            build_premiere_format_selector,
            mobile_conversion_available,
        )

        try:
            total = len(entries)
            if total == 0:
                self._emit(DownloadEvents.FINISHED)
                return
            self._emit(DownloadEvents.PLAYLIST_INFO, count=total)

            self._validate_exports()
            if convert_to_3gp and is_audio:
                raise ValueError("3GP conversion cannot be combined with audio-only downloads")
            if convert_to_3gp and not mobile_conversion_available():
                raise RuntimeError(
                    "Configured FFmpeg lacks the MPEG-4 and libopencore_amrnb "
                    "encoders required for 3GP conversion")

            # Build format selector. Audio-only uses "bestaudio" (no video).
            if is_audio:
                format_selector = "bestaudio/best"
            elif convert_to_3gp or self._output_formats in (("3gp",), ("3g2",)):
                # The final format is QVGA 320x240. Never spend bandwidth
                # on an unrestricted source merely because a playlist item
                # differs; 480p is the recommended source ceiling.
                format_selector = "bestvideo[height<=480]+bestaudio/best[height<=480]"
            else:
                format_selector = build_premiere_format_selector(height)

            # Queue of downloaded files waiting for conversion.
            # Each item is a dict: {filepath, title, url, index}
            conversion_queue: queue.Queue = queue.Queue()
            all_downloaded = threading.Event()

            if parallel > 1:
                self._begin_parallel(total, parallel)

            # === Download tasks (producer) ===
            def download_task(sequence: int, entry) -> None:
                if self.cancelled:
                    return
                title = getattr(entry, "title", "video")
                index = getattr(entry, "index", 0)
                video_url = getattr(entry, "url", "")
                self._emit(DownloadEvents.VIDEO_START,
                           title=title, index=sequence, total=total,
                           playlist_index=index)

                downloaded_filepath = None
                try:
                    per_video_opts = self._base_opts_with_format(
                        dest_folder, format_selector, is_audio,
                        outtmpl=self._job_outtmpl(dest_folder))
                    if parallel > 1:
                        per_video_opts["progress_hooks"] = [
                            self._make_bundled_hook(sequence)]
                    with yt_dlp.YoutubeDL(per_video_opts) as ydl:
                        info = ydl.extract_info(video_url, download=True)
                        if isinstance(info, dict):
                            downloaded_filepath = self._resolve_downloaded_filepath(info)

                            actual_height = info.get("height", 0) or 0
                            actual_vcodec = info.get("vcodec", "unknown")
                            actual_ext = info.get("ext", "unknown")
                            target_label = f"{height}p" if height else "best"
                            self._emit("download_info",
                                       title=title,
                                       target=target_label,
                                       actual=f"{actual_height}p",
                                       codec=actual_vcodec,
                                       ext=actual_ext)
                    if not downloaded_filepath or not os.path.isfile(downloaded_filepath):
                        raise RuntimeError("yt-dlp completed without a final output file")
                    self._emit(DownloadEvents.VIDEO_DONE,
                               title=title, filepath=downloaded_filepath)

                    # Queue for conversion (unless audio-only).
                    if is_audio:
                        self._emit(DownloadEvents.CONVERSION_SKIPPED,
                                   title=title, reason="Audio only (MP3)")
                    else:
                        conversion_queue.put({
                            "filepath": downloaded_filepath,
                            "title": title,
                            "url": video_url,
                            "index": index,
                        })
                except DownloadCancelled:
                    return
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Skipping video %d: %s", index, exc)
                    self._emit(DownloadEvents.VIDEO_SKIPPED,
                               title=title, error=str(exc),
                               url=video_url, index=index)

            # === Conversion thread (consumer) ===
            def convert_worker():
                while True:
                    if self.cancelled:
                        return
                    try:
                        item = conversion_queue.get(timeout=1)
                    except queue.Empty:
                        if all_downloaded.is_set():
                            break
                        continue

                    filepath = item.get("filepath")
                    title = item.get("title", "video")
                    video_url = item.get("url", "")
                    index = item.get("index", 0)

                    try:
                        self._convert_download(filepath, title, video_url, preset,
                                               delete_original, convert_to_3gp, index)
                    except DownloadCancelled:
                        return

            # Start the conversion consumer, then run downloads (possibly
            # in parallel) on this worker thread. Conversion overlaps the
            # remaining downloads.
            cv_thread = threading.Thread(target=convert_worker, daemon=True)
            cv_thread.start()

            try:
                self._run_entries(entries, parallel, download_task)
            finally:
                all_downloaded.set()
            if not self.cancelled:
                self._emit(DownloadEvents.ALL_DOWNLOADED, count=total)
            cv_thread.join()

            if self.cancelled:
                self._emit(DownloadEvents.CANCELLED)
            else:
                self._emit(DownloadEvents.FINISHED)
        except Exception as exc:  # noqa: BLE001
            logger.exception("Playlist download failed")
            self._emit(DownloadEvents.ERROR, error=str(exc))

    def _emit(self, event_type: str, **payload: Any) -> None:
        """Push an event through the callback. Never raises."""
        if event_type == DownloadEvents.VIDEO_START:
            self._last_progress_emit = 0.0
        try:
            self._callback({"type": event_type, **payload})
        except Exception:  # noqa: BLE001 - callback errors must not crash the worker
            logger.exception("Event callback failed for %s", event_type)

    @staticmethod
    def _resolve_downloaded_filepath(info: dict[str, Any]) -> Optional[str]:
        """Return an existing final postprocessed output path from yt-dlp data."""
        candidates: list[str] = []
        for key in ("filepath", "_filename"):
            value = info.get(key)
            if isinstance(value, str):
                candidates.append(value)
        requested = info.get("requested_downloads") or []
        if isinstance(requested, list):
            for item in requested:
                if isinstance(item, dict) and isinstance(item.get("filepath"), str):
                    candidates.append(item["filepath"])
        # Prefer yt-dlp's merged MP4 output before stream intermediates. The
        # latter may remain briefly after postprocessing, but are not valid
        # conversion inputs for a video+audio download.
        merged_candidates: list[str] = []
        for candidate in candidates:
            base, _ = os.path.splitext(candidate)
            merged_candidates.append(f"{base}.mp4")
        for candidate in merged_candidates + candidates:
            if os.path.isfile(candidate):
                return candidate
        return None

    def _progress_hook(self, data: dict[str, Any]) -> None:
        """yt-dlp calls this hook during a download.

        We translate the raw yt-dlp dict into a smaller, UI-friendly
        progress event, and we honor the cancel flag.
        """
        if self.cancelled:
            raise DownloadCancelled()

        status = data.get("status")
        if status != "downloading":
            return

        total = data.get("total_bytes") or data.get("total_bytes_estimate")
        downloaded = data.get("downloaded_bytes", 0)
        if total:
            progress = min(downloaded / total, 1.0)
        else:
            # Unknown size - report 0 so the UI shows an indeterminate bar.
            progress = 0.0

        speed = data.get("speed") or 0
        eta = data.get("eta") or 0
        if not self._should_emit_progress(progress):
            return
        self._emit(DownloadEvents.PROGRESS,
                   progress=progress,
                   speed=speed,
                   eta=eta,
                   downloaded_bytes=downloaded,
                   total_bytes=total or 0)

    def _base_opts(self, dest_folder: str, quality: str,
                   outtmpl: Optional[str] = None) -> dict[str, Any]:
        """Build the yt-dlp options shared by video and playlist downloads."""
        opts: dict[str, Any] = {
            "outtmpl": outtmpl or self._single_outtmpl(dest_folder),
            # Windows-safe filenames WITHOUT stripping Unicode: keeps
            # Hindi/Devanagari (and other non-ASCII) words in titles.
            # (Old "restrictfilenames" wiped all Devanagari to nothing.)
            "windowsfilenames": True,
            # Don't spam the console - we have our own log widget.
            "quiet": True,
            "no_warnings": True,
            # Continue partial downloads if the file already exists.
            "continue_dl": True,
            "retries": 3,
            "fragment_retries": 3,
            "extractor_retries": 2,
            "socket_timeout": 30,
            # Download DASH/HLS fragments in parallel.
            "concurrent_fragment_downloads": CONCURRENT_FRAGMENTS,
            # Our progress hook - runs on the worker thread.
            "progress_hooks": [self._progress_hook],
            # Use a simple merge-and-embed strategy for the final file.
            "merge_output_format": "mp4",
        }
        opts["format"] = self._format_selector(quality)
        # For audio-only downloads, attach the MP3 postprocessor so the
        # output is a real ``.mp3`` file rather than a raw ``.webm``.
        if quality == "audio":
            opts["postprocessors"] = self.audio_postprocessors()
        self._apply_cookies(opts)
        return opts

    def _base_opts_with_format(
        self,
        dest_folder: str,
        format_selector: str,
        is_audio: bool = False,
        outtmpl: Optional[str] = None,
    ) -> dict[str, Any]:
        """Like :meth:`_base_opts`, but with an explicit format selector.

        Used by the fetch-first download methods where the caller has
        already inspected the available formats and picked one.

        For video downloads, includes ``format_sort`` so that among
        streams of the same resolution, yt-dlp prefers H.264 (avc1).

        For audio-only downloads, omits ``format_sort`` and
        ``merge_output_format`` (they interfere with MP3 extraction)
        and adds the FFmpegExtractAudio postprocessor.
        """
        opts: dict[str, Any] = {
            "outtmpl": outtmpl or self._single_outtmpl(dest_folder),
            # Windows-safe filenames WITHOUT stripping Unicode: keeps
            # Hindi/Devanagari (and other non-ASCII) words in titles.
            "windowsfilenames": True,
            "quiet": True,
            "no_warnings": True,
            "continue_dl": True,
            "retries": 3,
            "fragment_retries": 3,
            "extractor_retries": 2,
            "socket_timeout": 30,
            "concurrent_fragment_downloads": CONCURRENT_FRAGMENTS,
            "progress_hooks": [self._progress_hook],
            "format": format_selector,
            # Force single-video download even if the URL contains a
            # playlist parameter (e.g. watch?v=...&list=RD...). Without
            # this, yt-dlp downloads the entire Mix playlist.
            "noplaylist": True,
        }
        if is_audio:
            # Audio-only: add MP3 postprocessor. Don't set merge_output_format
            # (it would force MP4 container) or format_sort (it would
            # prefer video streams over audio-only).
            opts["postprocessors"] = self.audio_postprocessors()
        else:
            # Video: merge into MP4, prefer H.264 among same-resolution
            # streams to minimize conversion.
            opts["merge_output_format"] = "mp4"
            opts["format_sort"] = ["res", "+vcodec:avc1"]
        self._apply_cookies(opts)
        return opts

    def _apply_cookies(self, opts: dict[str, Any]) -> None:
        """Inject the cookies file option into *opts* if set.

        Called by both ``_base_opts`` and ``_base_opts_with_format`` so
        every download path benefits. Mutates *opts* in place.
        """
        if self._cookies_file is not None:
            opts["cookiefile"] = self._cookies_file

    @staticmethod
    def _format_selector(quality: str) -> str:
        """Translate a UI quality choice into a yt-dlp format string.

        yt-dlp format strings use a fallback syntax: the first expression
        that matches wins. We always end with ``/best`` so the download
        never fails purely because a higher quality was unavailable.
        """
        if quality == "best":
            return "bestvideo+bestaudio/best"
        if quality == "1080p":
            return ("bestvideo[height<=1080]+bestaudio/"
                    "best[height<=1080]/best")
        if quality == "720p":
            return ("bestvideo[height<=720]+bestaudio/"
                    "best[height<=720]/best")
        if quality == "audio":
            # Extract audio and re-encode to mp3 for portability.
            # The caller adds the postprocessor separately.
            return "bestaudio/best"
        # Unknown quality -> safest fallback.
        return "best"

    @staticmethod
    def audio_postprocessors() -> list[dict[str, Any]]:
        """yt-dlp postprocessor chain used when quality == 'audio'."""
        return [{
            "key": "FFmpegExtractAudio",
            "preferredcodec": "mp3",
            "preferredquality": "192",
        }]
