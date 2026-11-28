"""
Thumbnail loader
================

Loads YouTube thumbnails asynchronously and caches them in memory.

Threading model
---------------
Call :meth:`ThumbnailLoader.load` from the main thread. It returns
immediately. If the image is in the cache, the callback is invoked
synchronously (still on the main thread). Otherwise a worker thread
fetches the image, decodes it into a ``CTkImage``, and schedules the
callback via ``after(0)`` so the caller never has to worry about
thread safety.

A bounded LRU cache prevents unbounded memory growth on long playlists.
"""

from __future__ import annotations

import io
import logging
import queue
import threading
from collections import OrderedDict
from typing import Callable, Optional

import customtkinter as ctk
from PIL import Image, UnidentifiedImageError

logger = logging.getLogger(__name__)


# Type alias for the callback. Receives the URL and the loaded image
# (or None if loading failed).
ThumbnailCallback = Callable[[str, Optional[ctk.CTkImage]], None]


class ThumbnailLoader:
    """Async thumbnail fetcher with an in-memory LRU cache.

    Parameters
    ----------
    master:
        A Tk widget used to schedule callbacks on the main thread via
        ``after(0)``. Typically the main :class:`ctk.CTk` window.
    cache_size:
        Max number of thumbnails to keep in memory. Default 64.
    default_size:
        ``(width, height)`` in pixels for the rendered thumbnail.
    """

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        cache_size: int = 64,
        default_size: tuple[int, int] = (160, 90),
        max_concurrent: int = 6,
    ) -> None:
        self._master = master
        self._default_size = default_size
        # OrderedDict gives us O(1) LRU eviction.
        self._cache: "OrderedDict[str, ctk.CTkImage]" = OrderedDict()
        self._cache_size = cache_size
        # Tracks URLs currently being fetched so we don't start dupes.
        self._in_flight: dict[str, list[ThumbnailCallback]] = {}
        # Fixed worker pool: one job queue + a handful of daemon threads.
        # The old design spawned one thread per URL (all but six blocked
        # on a semaphore) — a 1000-video playlist created ~1000 threads.
        self._jobs: queue.Queue = queue.Queue()
        self._dispatch_queue: queue.Queue = queue.Queue()
        self._workers: list[threading.Thread] = []
        for i in range(max(1, max_concurrent)):
            worker = threading.Thread(
                target=self._worker_loop,
                name=f"thumb-worker-{i}",
                daemon=True,
            )
            worker.start()
            self._workers.append(worker)
        # Drain completed images on the main thread. Started here (main
        # thread) so worker threads never call Tk's after() directly.
        self._schedule_drain()

    def load(self, url: str, callback: ThumbnailCallback) -> None:
        """Begin loading *url* and invoke *callback* when done.

        If the image is already cached, the callback fires synchronously
        on the calling thread. Otherwise it fires on the main thread via
        a poll loop once a worker finishes.
        """
        if not url:
            callback(url, None)
            return

        # Cache hit.
        if url in self._cache:
            # Refresh LRU position.
            self._cache.move_to_end(url)
            callback(url, self._cache[url])
            return

        # Already fetching this URL - queue the callback.
        if url in self._in_flight:
            self._in_flight[url].append(callback)
            return

        # New fetch.
        self._in_flight[url] = [callback]
        self._jobs.put(url)

    # ------------------------------------------------------------------
    # Worker pool
    # ------------------------------------------------------------------

    def _worker_loop(self) -> None:
        while True:
            url = self._jobs.get()
            if url is None:
                return
            image = self._download_and_decode(url)
            self._dispatch_queue.put((url, image))

    def _schedule_drain(self) -> None:
        try:
            self._master.after(50, self._drain)
        except Exception:  # noqa: BLE001 — window may be destroyed
            pass

    def _drain(self) -> None:
        """Main thread: dispatch completed images and reschedule."""
        try:
            while True:
                url, image = self._dispatch_queue.get_nowait()
                self._dispatch(url, image)
        except queue.Empty:
            pass
        except Exception:  # noqa: BLE001
            logger.exception("Thumbnail dispatch failed")
        finally:
            self._schedule_drain()

    def _download_and_decode(self, url: str) -> Optional[ctk.CTkImage]:
        """Download *url* and decode into a CTkImage. Returns None on error."""
        try:
            import urllib.request
            req = urllib.request.Request(
                url, headers={"User-Agent": "Media Team YT Downloader"})
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = resp.read()
            pil_image = Image.open(io.BytesIO(data)).convert("RGB")
            # Use the lightweight CTkImage so it scales nicely on HiDPI.
            ctk_image = ctk.CTkImage(
                light_image=pil_image,
                dark_image=pil_image,
                size=self._default_size,
            )
            return ctk_image
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            logger.warning("Thumbnail fetch failed for %s: %s", url, exc)
            return None
        except Exception as exc:  # noqa: BLE001 - never let worker crash
            logger.warning("Thumbnail fetch failed for %s: %s", url, exc)
            return None

    # ------------------------------------------------------------------
    # Main-thread dispatcher
    # ------------------------------------------------------------------

    def _dispatch(self, url: str, image: Optional[ctk.CTkImage]) -> None:
        """Runs on the main thread. Updates cache and fires callbacks."""
        if image is not None:
            # Insert into cache, evicting the oldest entry if needed.
            self._cache[url] = image
            if len(self._cache) > self._cache_size:
                self._cache.popitem(last=False)

        callbacks = self._in_flight.pop(url, [])
        for cb in callbacks:
            try:
                cb(url, image)
            except Exception:  # noqa: BLE001
                logger.exception("Thumbnail callback raised")


# ---------------------------------------------------------------------------
# Placeholder helper
# ---------------------------------------------------------------------------

_PLACEHOLDER_CACHE: dict[tuple[int, int], ctk.CTkImage] = {}


def make_placeholder(size: tuple[int, int] = (160, 90)) -> ctk.CTkImage:
    """Return a small gray placeholder image used while loading.

    Cached per size so a large playlist doesn't create thousands of
    identical PIL/Tk images.
    """
    cached = _PLACEHOLDER_CACHE.get(size)
    if cached is not None:
        return cached
    try:
        from .theme import COLOR_SURFACE_HOVER
    except ImportError:
        from src.theme import COLOR_SURFACE_HOVER  # type: ignore[no-redef]
    pil_image = Image.new("RGB", size, color=COLOR_SURFACE_HOVER)
    image = ctk.CTkImage(
        light_image=pil_image,
        dark_image=pil_image,
        size=size,
    )
    _PLACEHOLDER_CACHE[size] = image
    return image
