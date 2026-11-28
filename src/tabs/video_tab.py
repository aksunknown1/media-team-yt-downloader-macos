"""
Video Downloader tab (fetch-first workflow)
===========================================

State machine::

    IDLE  --[Fetch]-->  FETCHING  --[ok]-->  READY
                         |                    |
                       [err]                [Download]
                         v                    v
                        IDLE              DOWNLOADING
                                              |
                                          [done/cancel/err]
                                              v
                                            IDLE

In IDLE, only the URL input + Fetch button are enabled.
In FETCHING, the Fetch button is disabled and a status pill shows "Fetching".
In READY, a :class:`VideoPreview` is shown with real available formats.
In DOWNLOADING, the preview stays visible (read-only) and the progress
card updates as usual.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
import queue
import threading
from tkinter import filedialog, messagebox, StringVar
from typing import Optional

import customtkinter as ctk

from ..components import (
    Card, LogView, ScrollableContainer, StatusPill, VideoPreview,
)
from ..converter import QualityPreset
from ..downloader import Downloader, DownloadEvents
from ..metadata import AUDIO_QUALITY_LABEL, VideoInfo, fetch_video_info
from ..theme import (
    COLOR_ACCENT,
    COLOR_ACCENT_HOVER,
    COLOR_BORDER,
    COLOR_BG,
    COLOR_ERROR,
    COLOR_SURFACE_HOVER,
    COLOR_TEXT,
    COLOR_TEXT_MUTED,
    FONT_BODY,
    FONT_BODY_BOLD,
    FONT_HEADING,
    FONT_SMALL,
    GAP_ELEMENT,
    GAP_SECTION,
    HEIGHT_BUTTON,
    HEIGHT_INPUT,
    RADIUS_BUTTON,
    RADIUS_INPUT,
)
from ..thumbnail import ThumbnailLoader
from ..utils import (
    default_download_dir,
    is_valid_youtube_url,
    is_writable_folder,
    sanitize_log_text,
)

from .. import exports
from ..components.workspace import disclosure, workspace_heading

POLL_INTERVAL_MS = 100


@dataclass(frozen=True)
class VideoJob:
    url: str
    title: str
    destination: str
    cookies_file: Optional[str]
    formats: tuple[str, ...]
    audio: bool
    height: Optional[int]
    selector: str
    preset: QualityPreset
    delete_original: bool
    summary: str
    source_label: str
    video_id: str


@dataclass
class ActiveVideoJob:
    job: VideoJob
    downloader: Downloader
    conversion_ready: Optional[threading.Event] = None
    lane: Optional[str] = None
    phase: str = "Downloading"
    progress: float = 0.0
    failed: bool = False
    cancelling: bool = False


class VideoTab(ctk.CTkFrame):
    """UI tab for downloading a single video (fetch-first workflow)."""

    def __init__(self, master: ctk.CTkBaseClass) -> None:
        super().__init__(master, fg_color="transparent")
        # The thumbnail loader is created lazily once we have a parent
        # Tk window, because it needs ``after()`` for scheduling.
        self._thumbnail_loader: Optional[ThumbnailLoader] = None

        # Download state.
        self._event_queue: queue.Queue[dict] = queue.Queue()

        # Metadata fetch state.
        self._fetch_worker: Optional[threading.Thread] = None
        self._video_info: Optional[VideoInfo] = None
        self._video_preview: Optional[VideoPreview] = None
        # Fetch generation counter. Each new fetch increments this; if a
        # stale fetch result arrives (because the user started a new
        # fetch or cancelled), we ignore it.
        self._fetch_generation: int = 0
        # Source quality that was selected before 3GP mode was enabled;
        # restored when the user unchecks 3GP (or disables conversion).
        self._pre_3gp_label: Optional[str] = None
        # Event used to cancel the in-flight metadata subprocess.
        self._fetch_cancel_event: Optional[threading.Event] = None
        # Suppress settings writes while restoring saved values.
        self._settings_loading = False

        self._pending_jobs: list[VideoJob] = []
        self._failed_jobs: list[VideoJob] = []
        self._completed_jobs: list[VideoJob] = []
        self._active_jobs: dict[int, ActiveVideoJob] = {}
        self._next_job_id = 0
        self._queue_progress_labels: dict[int, ctk.CTkLabel] = {}
        self._last_quality: Optional[str] = None
        self._last_output_folder: Optional[str] = None
        self._drain_queue = False
        self._fetching = False

        self._build_ui()
        self._refresh_queue()
        self.after(POLL_INTERVAL_MS, self._poll_events)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        # Wrap all 4 cards in a scrollable container so that if the
        # window is too small (or the content too tall, e.g. after a
        # fetch), the user can scroll to reach the log card.
        self._scroll = ScrollableContainer(self)
        self._scroll.grid(row=0, column=0, sticky="nsew")
        container = self._scroll.content
        workspace_heading(container, "Single video", "Fetch a video, choose an output and click Download.")

        # === Card 1: URL + folder + fetch button ======================
        setup_card = Card(container, title="Source")
        setup_card.pack(fill="x", pady=(0, GAP_SECTION))

        # URL row
        url_row = ctk.CTkFrame(setup_card.content, fg_color="transparent")
        url_row.grid(row=0, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        url_row.columnconfigure(1, weight=1)
        ctk.CTkLabel(url_row, text="Video URL", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        self.url_entry = ctk.CTkEntry(
            url_row,
            placeholder_text="https://www.youtube.com/watch?v=...",
            height=HEIGHT_INPUT, corner_radius=RADIUS_INPUT,
            fg_color=COLOR_BG, border_color=COLOR_BORDER,
        )
        self.url_entry.grid(row=1, column=0, columnspan=2, sticky="ew",
                            padx=(0, 8))
        self.fetch_btn = ctk.CTkButton(
            url_row, text="Fetch", width=100,
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff", font=FONT_BODY_BOLD,
            command=self._start_fetch,
        )
        self.fetch_btn.grid(row=1, column=2, sticky="e")
        self.cancel_fetch_btn = ctk.CTkButton(
            url_row, text="Cancel fetch", width=100, height=HEIGHT_BUTTON,
            fg_color=COLOR_SURFACE_HOVER, hover_color=COLOR_BORDER,
            command=self._cancel_fetch)
        self.cancel_fetch_btn.grid(row=1, column=2, sticky="e")
        self.cancel_fetch_btn.grid_remove()
        self.url_entry.bind("<Return>", lambda _event: self.fetch_btn.invoke())

        output_card = Card(container, title="Output")

        # Folder row
        folder_row = ctk.CTkFrame(output_card.content, fg_color="transparent")
        folder_row.grid(row=1, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        folder_row.columnconfigure(0, weight=1)
        ctk.CTkLabel(folder_row, text="Save to folder (optional)", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        self._default_folder = default_download_dir()
        self.folder_var = StringVar(value=self._default_folder)
        self.folder_entry = ctk.CTkEntry(
            folder_row, textvariable=self.folder_var,
            height=HEIGHT_INPUT, corner_radius=RADIUS_INPUT,
            fg_color=COLOR_BG, border_color=COLOR_BORDER,
        )
        self.folder_entry.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            folder_row, text="Browse", width=100,
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_SURFACE_HOVER, hover_color=COLOR_BORDER,
            text_color=COLOR_TEXT, font=FONT_BODY_BOLD,
            command=self._browse_folder,
        ).grid(row=1, column=1, sticky="e")

        # Cookies file row - lets the user upload a .txt cookies file
        # to work around YouTube's "Sign in to confirm you're not a bot"
        # error. The file must be in Netscape cookie format (exportable
        # via browser extensions like "Get cookies.txt LOCALLY").
        cookies_row = ctk.CTkFrame(setup_card.content, fg_color="transparent")
        cookies_row.grid(row=2, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        cookies_row.columnconfigure(0, weight=1)
        ctk.CTkLabel(cookies_row, text="Cookies file (optional)",
                     font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        self.cookies_file_var = StringVar(value="")
        self.cookies_file_entry = ctk.CTkEntry(
            cookies_row, textvariable=self.cookies_file_var,
            placeholder_text="No cookies file selected",
            height=HEIGHT_INPUT, corner_radius=RADIUS_INPUT,
            fg_color=COLOR_BG, border_color=COLOR_BORDER,
        )
        self.cookies_file_entry.grid(row=1, column=0, sticky="ew", padx=(0, 8))
        ctk.CTkButton(
            cookies_row, text="Browse", width=100,
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_SURFACE_HOVER, hover_color=COLOR_BORDER,
            text_color=COLOR_TEXT, font=FONT_BODY_BOLD,
            command=self._browse_cookies_file,
        ).grid(row=1, column=1, sticky="e")

        # Conversion settings row - quality preset + delete-original + 3GP checkbox.
        from ..converter import QUALITY_PRESETS, DEFAULT_PRESET_INDEX
        convert_row = ctk.CTkFrame(output_card.content, fg_color="transparent")
        convert_row.grid(row=3, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        convert_row.columnconfigure(2, weight=1)
        ctk.CTkLabel(convert_row, text="Format", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(row=0, column=0, sticky="w")
        self.output_menu = ctk.CTkOptionMenu(
            convert_row, values=list(exports.MODES), width=174,
            height=HEIGHT_INPUT, fg_color=COLOR_SURFACE_HOVER,
            button_color=COLOR_BORDER, button_hover_color=COLOR_ACCENT,
            dropdown_fg_color=COLOR_SURFACE_HOVER, font=FONT_BODY,
            command=self._on_output_change)
        self.output_menu.grid(row=1, column=0, sticky="w", padx=(0, 12))

        ctk.CTkLabel(convert_row, text="H.264 quality", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(row=0, column=1, sticky="w")
        self.quality_menu = ctk.CTkOptionMenu(
            convert_row, values=[p.label for p in QUALITY_PRESETS], width=150,
            height=HEIGHT_INPUT, fg_color=COLOR_SURFACE_HOVER,
            button_color=COLOR_BORDER, button_hover_color=COLOR_ACCENT,
            dropdown_fg_color=COLOR_SURFACE_HOVER, font=FONT_BODY)
        self.quality_menu.set(QUALITY_PRESETS[DEFAULT_PRESET_INDEX].label)
        self.quality_menu.grid(row=1, column=1, sticky="w", padx=(0, 12))

        self.delete_original_check = ctk.CTkCheckBox(
            convert_row, text="Remove source after export",
            command=self._on_delete_original_toggle, font=FONT_SMALL,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT, border_color=COLOR_BORDER)
        self.delete_original_check.grid(row=1, column=2, sticky="w")
        self.delete_original_check.select()
        self._delete_original = True
        self._convert_3gp = False
        disclosure(setup_card.content, "cookies", cookies_row, 1)

        # Action buttons (Download + Cancel + Open folder). Disabled
        # until a preview is loaded.
        button_row = ctk.CTkFrame(self, fg_color="transparent")
        button_row.grid(row=1, column=0, sticky="ew", pady=(12, 0))
        self.download_btn = ctk.CTkButton(
            button_row, text="Download", width=112,
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff", font=FONT_BODY_BOLD,
            state="disabled", command=self._start_download,
        )
        self.download_btn.pack(side="left", padx=(0, 8))
        self.cancel_btn = ctk.CTkButton(
            button_row, text="Cancel active", width=84,
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_SURFACE_HOVER, hover_color=COLOR_BORDER,
            text_color=COLOR_ERROR, font=FONT_BODY_BOLD,
            state="disabled", command=self._cancel_download,
        )
        self.cancel_btn.pack(side="left", padx=(0, 8))
        # Open folder button - opens the videos/ subfolder in the
        # system file manager. Enabled only after a download completes
        # (or whenever the subfolder exists).
        self.open_folder_btn = ctk.CTkButton(
            button_row, text="Open folder", width=94,
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_SURFACE_HOVER, hover_color=COLOR_BORDER,
            text_color=COLOR_TEXT, font=FONT_BODY_BOLD,
            command=self._open_folder,
        )
        self.open_folder_btn.pack(side="left")

        # === Card 2: Preview (initially a placeholder) ================
        self.preview_card = Card(container, title="Video preview")
        self.preview_card.pack(fill="x", pady=(0, GAP_SECTION))
        # Empty state hint.
        self._preview_empty_label = ctk.CTkLabel(
            self.preview_card.content,
            text="Fetch a video to see its title, thumbnail and qualities.",
            font=FONT_BODY, text_color=COLOR_TEXT_MUTED,
        )
        self._preview_empty_label.pack(pady=(10, 10))
        output_card.pack(fill="x", pady=(0, GAP_SECTION))

        queue_card = Card(container, title="Download queue")
        queue_card.pack(fill="x", pady=(0, GAP_SECTION))
        toolbar = ctk.CTkFrame(queue_card.content, fg_color="transparent")
        toolbar.pack(fill="x", pady=(0, 6))
        self.queue_status = ctk.CTkLabel(toolbar, text="", anchor="w",
                                        font=FONT_SMALL, text_color=COLOR_TEXT_MUTED)
        self.queue_status.pack(side="left", fill="x", expand=True)
        self.queue_rows = ctk.CTkScrollableFrame(
            queue_card.content, height=118, fg_color="transparent")

        # === Card 3: Progress ==========================================
        progress_card = Card(container, title="Download activity")
        progress_card.pack(fill="x", pady=(0, GAP_SECTION))

        top_row = ctk.CTkFrame(progress_card.content, fg_color="transparent")
        top_row.grid(row=0, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        top_row.columnconfigure(1, weight=1)
        self.status_pill = StatusPill(top_row, text="Ready", status="ready")
        self.status_pill.grid(row=0, column=0, sticky="w")
        self.percent_label = ctk.CTkLabel(
            top_row, text="0%", font=FONT_HEADING, text_color=COLOR_TEXT,
        )
        self.percent_label.grid(row=0, column=1, sticky="e")

        self.progress = ctk.CTkProgressBar(
            progress_card.content, height=10, corner_radius=6,
            progress_color=COLOR_ACCENT, fg_color=COLOR_SURFACE_HOVER,
        )
        self.progress.set(0)
        self.progress.grid(row=1, column=0, sticky="ew", pady=(0, GAP_ELEMENT))

        stats_row = ctk.CTkFrame(progress_card.content, fg_color="transparent")
        stats_row.grid(row=2, column=0, sticky="ew")
        stats_row.columnconfigure(1, weight=1)
        ctk.CTkLabel(stats_row, text="Speed", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=0, sticky="w", padx=(0, 12))
        self.speed_label = ctk.CTkLabel(
            stats_row, text="0 B/s", font=FONT_BODY_BOLD,
            text_color=COLOR_TEXT)
        self.speed_label.grid(row=0, column=1, sticky="w")
        ctk.CTkLabel(stats_row, text="Size", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=2, sticky="w", padx=(16, 4))
        self.size_label = ctk.CTkLabel(
            stats_row, text="-- / --", font=FONT_BODY_BOLD,
            text_color=COLOR_TEXT)
        self.size_label.grid(row=0, column=3, sticky="w", padx=(0, 16))
        ctk.CTkLabel(stats_row, text="ETA", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=4, sticky="w", padx=(0, 4))
        self.eta_label = ctk.CTkLabel(
            stats_row, text="--:--", font=FONT_BODY_BOLD,
            text_color=COLOR_TEXT)
        self.eta_label.grid(row=0, column=5, sticky="w")

        # === Card 4: Log ===============================================
        log_card = Card(container)
        log_card.pack(fill="x")
        self.log_view = LogView(log_card.content, height=100)
        self.log_view.grid(row=1, column=0, sticky="ew")
        disclosure(log_card.content, "activity log", self.log_view, 0)

    # ------------------------------------------------------------------
    # Persisted settings
    # ------------------------------------------------------------------

    def apply_settings(self, data: dict) -> None:
        """Restore saved folder/cookies/conversion options."""
        self._settings_loading = True
        try:
            folder = (data.get("video_folder") or data.get("folder") or "").strip()
            if folder:
                self._default_folder = folder
                self.folder_var.set(folder)
            cookies = (data.get("video_cookies", data.get("cookies")) or "").strip()
            if cookies:
                self.cookies_file_var.set(cookies)

            from ..converter import QUALITY_PRESETS
            preset = data.get("video_preset", data.get("quality_preset"))
            if preset in [p.label for p in QUALITY_PRESETS]:
                self.quality_menu.set(preset)

            mode = exports.saved_mode(data, "video")
            self.output_menu.set(mode)
            self._on_output_change(mode)

            if data.get("delete_original", True):
                self.delete_original_check.select()
            else:
                self.delete_original_check.deselect()
            self._on_delete_original_toggle()
        finally:
            self._settings_loading = False

    def persist_settings(self) -> None:
        """Write current folder/cookies/options to the settings file."""
        if self._settings_loading:
            return
        try:
            from .. import settings
            settings.update(
                video_folder=self._destination_folder(),
                video_cookies=self.cookies_file_var.get().strip(),
                video_preset=self._get_preset().label,
                video_output=self._output_mode(),
                delete_original=self._delete_original,
            )
        except Exception:  # noqa: BLE001 — settings must never crash the UI
            pass

    # ------------------------------------------------------------------
    # Lazy thumbnail loader accessor
    # ------------------------------------------------------------------

    def _get_thumbnail_loader(self) -> ThumbnailLoader:
        if self._thumbnail_loader is None:
            # Use the top-level Tk window for ``after()`` scheduling.
            root = self.winfo_toplevel()
            self._thumbnail_loader = ThumbnailLoader(root)
        return self._thumbnail_loader

    # ------------------------------------------------------------------
    # Fetch flow
    # ------------------------------------------------------------------

    def _start_fetch(self) -> None:
        url = self.url_entry.get().strip()
        if not is_valid_youtube_url(url):
            self._show_error("Invalid URL",
                             "Please enter a valid YouTube video URL.")
            return
        # Clean the URL (strip start_radio, pp, and other params that
        # can cause yt-dlp to hang on Mix playlists).
        from ..utils import clean_youtube_url
        url = clean_youtube_url(url)
        # Guard: don't start a second fetch if one is already running.
        # A cancelled fetch is allowed to be replaced immediately.
        if (self._fetch_worker is not None
                and self._fetch_worker.is_alive()
                and not (self._fetch_cancel_event is not None
                         and self._fetch_cancel_event.is_set())):
            return

        # Increment generation so any in-flight stale fetch result is
        # ignored when it arrives.
        self._fetch_generation += 1
        # Tear down any previous preview so we start fresh.
        self._clear_preview()
        self._video_info = None
        self._pre_3gp_label = None
        self._fetching = True
        self.fetch_btn.grid_remove()
        self.cancel_fetch_btn.grid()
        self._refresh_queue()
        if not self._active_jobs:
            self.status_pill.set_status("info", "Fetching")
        self.log_view.append(f"Fetching metadata: {url}", "info")

        # Run metadata fetch on a worker thread. Pass the current
        # generation so we can detect stale results.
        current_gen = self._fetch_generation
        cookies_file = self._get_cookies_file()
        cancel_event = threading.Event()
        self._fetch_cancel_event = cancel_event
        self._fetch_worker = threading.Thread(
            target=self._fetch_worker_impl,
            args=(url, current_gen, cookies_file, cancel_event),
            daemon=True,
        )
        self._fetch_worker.start()

    def _fetch_worker_impl(
        self,
        url: str,
        generation: int,
        cookies_file: Optional[str],
        cancel_event: threading.Event,
    ) -> None:
        """Runs on a worker thread.

        Pushes the result onto the event queue (thread-safe) instead of
        calling ``after(0)`` directly, because Tk's ``after`` is not
        thread-safe. Includes the generation so the main thread can
        discard stale results.
        """
        try:
            info = fetch_video_info(url, cookies_file=cookies_file,
                                    cancel_event=cancel_event)
            self._event_queue.put({
                "type": "_fetch_success",
                "info": info,
                "generation": generation,
            })
        except Exception as exc:  # noqa: BLE001
            self._event_queue.put({
                "type": "_fetch_error",
                "error": str(exc),
                "generation": generation,
            })

    def _on_fetch_success(self, info: VideoInfo) -> None:
        self._video_info = info
        self._finish_fetch()
        if not self._active_jobs:
            self.status_pill.set_status("info", "Ready")
        self.log_view.append(
            f"  Title: {info.title}  ({info.duration_label})", "success")
        self.log_view.append(
            f"  Available qualities: "
            f"{', '.join(f.label for f in info.formats)}", "muted")

        # Tear down any previous preview, then hide the empty-state
        # label before adding the new preview so they don't both show.
        if self._video_preview is not None:
            self._video_preview.destroy()
            self._video_preview = None
        if self._preview_empty_label is not None:
            self._preview_empty_label.pack_forget()

        self._video_preview = VideoPreview(
            self.preview_card.content,
            video_info=info,
            thumbnail_loader=self._get_thumbnail_loader(),
            on_quality_change=self._on_quality_selected,
        )
        self._video_preview.pack(fill="x", pady=(8, 16))
        if info.formats and all(fmt.is_audio for fmt in info.formats):
            self.output_menu.set(exports.AUDIO)
            self._on_output_change(exports.AUDIO)

        # If 3GP was enabled before fetching, the new preview defaults to
        # "Best available". Switch it to the 480p source ceiling now.
        if self._convert_3gp:
            self._pre_3gp_label = self._video_preview._quality_menu.get()
            self._apply_3gp_quality()
        self._update_convert_controls_state()
        if self._output_mode() != exports.AUDIO:
            menu = self._video_preview._quality_menu
            for fmt in info.formats:
                if fmt.label == self._last_quality and fmt.display_label in menu.cget("values"):
                    menu.set(fmt.display_label)
                    self._video_preview._handle_quality_change(fmt.display_label)
                    break

    def _on_fetch_error(self, error: str) -> None:
        self._finish_fetch()
        if not self._active_jobs:
            self.status_pill.set_status("error", "Fetch failed")
        self.log_view.append(f"Fetch error: {sanitize_log_text(error)}",
                             "error")

    def _clear_preview(self) -> None:
        """Reset the preview card to its empty state.

        Tears down the current preview (if any) and re-shows the
        empty-state hint label.
        """
        if self._video_preview is not None:
            self._video_preview.destroy()
            self._video_preview = None
        # (Re)create the empty-state label if needed, then show it.
        if (self._preview_empty_label is None
                or not self._preview_empty_label.winfo_exists()):
            self._preview_empty_label = ctk.CTkLabel(
                self.preview_card.content,
                text="Fetch a video to see its title, thumbnail and qualities.",
                font=FONT_BODY, text_color=COLOR_TEXT_MUTED,
            )
        self._preview_empty_label.pack(pady=(20, 20))

    # ------------------------------------------------------------------
    # Download flow
    # ------------------------------------------------------------------

    def _snapshot_job(self) -> Optional[VideoJob]:
        if self._fetching or self._video_info is None or self._video_preview is None:
            return None
        folder = self._destination_folder()
        if not is_writable_folder(folder):
            self._show_error("Invalid folder", "Choose a writable folder.")
            return None
        from ..utils import ensure_subfolder
        try:
            destination = ensure_subfolder(folder, "videos")
        except (OSError, ValueError) as exc:
            self._show_error("Cannot create download folder", str(exc))
            return None
        self._default_folder = folder
        self.persist_settings()
        fmt = self._video_preview.selected_format
        formats, audio, height, selector = self._output_settings(fmt)
        summary = self._output_mode()
        if not audio:
            summary += f" · {height}p" if height else " · Best available"
        label = exports.source_label(self._output_mode(), audio, height)
        return VideoJob(self._video_info.url, self._video_info.title, destination,
                        self._get_cookies_file(), formats, audio, height, selector,
                        self._get_preset(), self._delete_original, summary, label,
                        self._video_info.video_id)

    def _start_download(self) -> None:
        job = self._snapshot_job()
        if job is None:
            return
        self._pending_jobs.append(job)
        self._reset_download_form()
        if not self._active_jobs:
            self._drain_queue = True
        self._advance_queue()

    def _reset_download_form(self) -> None:
        selected = self._video_preview.selected_format
        self._last_quality = selected.label if selected and not selected.is_audio else None
        self.url_entry.delete(0, "end")
        self._clear_preview()
        self._video_info = None
        self._pre_3gp_label = None
        self._scroll.scroll_to_top()
        self.url_entry.focus_set()

    def _advance_queue(self) -> None:
        runs = self._active_jobs.values()
        for lane in ("GPU", "CPU"):
            if any(run.lane == lane and run.phase in ("Starting conversion", "Converting")
                   for run in runs):
                continue
            for run in runs:
                if run.lane == lane and run.phase == "Waiting to convert" and not run.cancelling:
                    run.phase = "Starting conversion"
                    run.conversion_ready.set()
                    break
        if self._drain_queue and self._pending_jobs and not any(
                run.phase == "Downloading" for run in runs):
            candidate = self._pending_jobs[0]
            # Identical videos can reuse the same source path. Wait for
            # the previous job to finish moving/deleting that source.
            source = candidate.video_id or candidate.url
            destination = os.path.normcase(os.path.abspath(candidate.destination))
            if not any((run.job.video_id or run.job.url) == source
                       and os.path.normcase(os.path.abspath(run.job.destination)) == destination
                       for run in runs):
                self._run_job(self._pending_jobs.pop(0))
        self._refresh_queue()

    def _refresh_queue(self) -> None:
        ready = self._video_info is not None and not self._fetching
        self.download_btn.configure(state="normal" if ready else "disabled")
        self.cancel_btn.configure(state="normal" if self._cancel_target() else "disabled")
        active = f" · {len(self._active_jobs)} active" if self._active_jobs else ""
        failed = f" · {len(self._failed_jobs)} failed" if self._failed_jobs else ""
        self.queue_status.configure(text=f"{len(self._pending_jobs)} waiting{active}{failed}")
        self._queue_progress_labels.clear()
        for row in self.queue_rows.winfo_children():
            row.destroy()
        if not (self._pending_jobs or self._active_jobs or self._failed_jobs or self._completed_jobs):
            self.queue_rows.pack_forget()
            return
        self.queue_rows.pack(fill="x")

        def add_row(job, prefix):
            row = ctk.CTkFrame(self.queue_rows, fg_color=COLOR_SURFACE_HOVER)
            row.pack(fill="x", pady=2)
            title = job.title if len(job.title) <= 52 else job.title[:51] + "…"
            ctk.CTkLabel(row, text=f"{prefix}{title}", anchor="w",
                         font=FONT_BODY_BOLD).grid(row=0, column=0, sticky="ew", padx=8)
            ctk.CTkLabel(row, text=job.summary, anchor="w", font=FONT_SMALL,
                         text_color=COLOR_TEXT_MUTED).grid(
                row=1, column=0, sticky="ew", padx=8)
            row.columnconfigure(0, weight=1)
            return row

        def action(row, column, label, command):
            ctk.CTkButton(row, text=label, width=65, height=25,
                          fg_color="transparent", border_width=1,
                          border_color=COLOR_BORDER, hover_color=COLOR_BORDER,
                          font=FONT_SMALL, command=command).grid(
                row=0, column=column, rowspan=2, padx=4)

        for job_id, run in self._active_jobs.items():
            row = add_row(run.job, "")
            label = ctk.CTkLabel(row, text="", font=FONT_SMALL, text_color=COLOR_TEXT_MUTED)
            label.grid(row=0, column=1, rowspan=2, padx=8)
            self._queue_progress_labels[job_id] = label
            self._update_queue_progress(job_id, run)
        for index, job in enumerate(self._pending_jobs):
            row = add_row(job, f"{index + 1}. ")
            if index:
                action(row, 1, "Move up", lambda i=index: self._move_up(i))
            action(row, 2, "Remove", lambda i=index: self._remove_job(i))
        for index, job in enumerate(self._failed_jobs):
            row = add_row(job, "Failed · ")
            action(row, 1, "Retry", lambda i=index: self._retry_job(i))
            action(row, 2, "Dismiss", lambda i=index: self._dismiss_job(i))

        for job in reversed(self._completed_jobs):
            row = add_row(job, "")
            ctk.CTkLabel(row, text="Download Complete", font=FONT_SMALL,
                         text_color=COLOR_TEXT_MUTED).grid(row=0, column=1, rowspan=2, padx=8)

    def _move_up(self, index: int) -> None:
        self._pending_jobs.insert(index - 1, self._pending_jobs.pop(index))
        self._advance_queue()

    def _remove_job(self, index: int) -> None:
        self._pending_jobs.pop(index)
        self._advance_queue()

    def _retry_job(self, index: int) -> None:
        self._pending_jobs.append(self._failed_jobs.pop(index))
        self._advance_queue()

    def _dismiss_job(self, index: int) -> None:
        self._failed_jobs.pop(index)
        self._refresh_queue()

    def _update_queue_progress(self, job_id: int, run: ActiveVideoJob) -> None:
        label = self._queue_progress_labels.get(job_id)
        if label is not None:
            text = "Cancelling" if run.cancelling else run.phase
            if run.lane and not run.cancelling:
                text += f" ({run.lane})"
            if not run.cancelling and run.phase in ("Downloading", "Converting"):
                text += f" · {run.progress:.0%}"
            label.configure(text=text)

    def _show_active_progress(self) -> None:
        run = next(iter(self._active_jobs.values()))
        phase = "Cancelling" if run.cancelling else run.phase
        status = {"Downloading": "downloading", "Cancelling": "warning"}.get(phase, "info")
        self.status_pill.set_status(status, phase)
        self.progress.set(run.progress)
        self.percent_label.configure(text=f"{run.progress:.0%}")
        self.speed_label.configure(text="—")
        self.size_label.configure(text="-- / --")
        self.eta_label.configure(text="--:--")
        self._speed_smoother = None

    def _run_job(self, job: VideoJob) -> None:
        job_id = self._next_job_id
        self._next_job_id += 1
        self._last_output_folder = job.destination
        self.log_view.append(f"Downloading: {job.title}", "info")
        self.log_view.append(f"  {job.summary} → {job.destination}", "muted")
        downloader = Downloader(
            lambda event: self._event_queue.put(dict(event, job_id=job_id)),
            job.cookies_file, output_formats=("mp3",) if job.audio else job.formats,
            source_label=job.source_label, schedule_conversion=True)
        self._active_jobs[job_id] = ActiveVideoJob(job, downloader)
        if len(self._active_jobs) == 1:
            self._show_active_progress()
        if job.formats or job.audio:
            target = downloader.download_video_premiere_ready
            args = (job.url, job.destination, job.height, job.audio,
                    job.preset, job.delete_original or job.audio)
        else:
            target = downloader.download_video_with_format
            args = (job.url, job.destination, job.selector)
        threading.Thread(target=target, args=args, daemon=True).start()

    def _end_job(self, job_id: int, status: str, label: str, failed=False) -> None:
        was_visible = job_id == next(iter(self._active_jobs))
        run = self._active_jobs.pop(job_id)
        if failed:
            self._failed_jobs.append(run.job)
        elif status == "success":
            self._completed_jobs.append(run.job)
            del self._completed_jobs[:-5]
        if self._active_jobs and was_visible:
            self._show_active_progress()
        elif not self._active_jobs:
            self.status_pill.set_status(status, label)
            if status == "success":
                self.progress.set(1)
                self.percent_label.configure(text="100%")
        self._advance_queue()

    def _cancel_target(self) -> Optional[ActiveVideoJob]:
        runs = self._active_jobs.values()
        if any(run.cancelling for run in runs):
            return None
        for run in runs:
            if run.phase in ("Starting conversion", "Converting"):
                return run
        return next((run for run in runs if run.phase == "Downloading"), None)

    def _cancel_download(self) -> None:
        run = self._cancel_target()
        if run is None:
            return
        run.cancelling = True
        run.downloader.cancel()
        if run is next(iter(self._active_jobs.values())):
            self._show_active_progress()
        self._refresh_queue()

    def _finish_fetch(self) -> None:
        self._fetching = False
        self.cancel_fetch_btn.grid_remove()
        self.fetch_btn.grid()
        self._refresh_queue()

    def _cancel_fetch(self) -> None:
        if self._fetching and self._fetch_cancel_event is not None:
            self._fetch_generation += 1
            self._fetch_cancel_event.set()
            self._fetch_worker = None
            self._finish_fetch()
            if not self._active_jobs:
                self.status_pill.set_status("warning", "Fetch cancelled")
            self.log_view.append("Fetch cancelled.", "warning")

    def request_cancel(self) -> None:
        """Public hook for the main window on close."""
        self._drain_queue = False
        for run in self._active_jobs.values():
            run.downloader.cancel()
        # Terminate any in-flight metadata subprocess.
        if self._fetch_cancel_event is not None:
            self._fetch_cancel_event.set()

    # ------------------------------------------------------------------
    # UI helpers
    # ------------------------------------------------------------------

    def _browse_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self._destination_folder())
        if chosen:
            self.folder_var.set(chosen)
            self.persist_settings()

    def _browse_cookies_file(self) -> None:
        """Open a file dialog to pick a cookies .txt file."""
        chosen = filedialog.askopenfilename(
            title="Select cookies file",
            filetypes=[("Cookies files", "*.txt"), ("All files", "*.*")],
        )
        if chosen:
            self.cookies_file_var.set(chosen)
            self.persist_settings()

    def _get_cookies_file(self) -> Optional[str]:
        """Return the path to the selected cookies file, or None."""
        path = self.cookies_file_var.get().strip()
        return path if path else None

    def _on_quality_selected(self, fmt) -> None:
        if fmt is not None:
            self._sync_output_to_quality(fmt.is_audio)

    def _sync_output_to_quality(self, is_audio: bool) -> None:
        mode = self._output_mode()
        if is_audio and mode != exports.AUDIO:
            mode = exports.AUDIO
        elif not is_audio and mode == exports.AUDIO:
            mode = exports.PREMIERE
        else:
            return
        self.output_menu.set(mode)
        self._on_output_change(mode)

    def _on_output_change(self, mode: str) -> None:
        was_phone = self._convert_3gp
        self._convert_3gp = mode in exports.PHONE_MODES
        if self._convert_3gp and not was_phone:
            if self._video_preview is not None:
                self._pre_3gp_label = self._video_preview._quality_menu.get()
            self._apply_3gp_quality()
        elif was_phone and not self._convert_3gp:
            self._restore_quality_after_3gp()
        self._update_convert_controls_state()
        self.persist_settings()

    def _pick_3gp_format(self):
        """Return the best source FormatChoice for 3GP (480p preferred)."""
        if self._video_info is None:
            return None
        video = [f for f in self._video_info.formats
                 if f.kind == "video_height" and f.height]
        if not video:
            return None
        exact = [f for f in video if f.height == 480]
        if exact:
            return exact[0]
        below = [f for f in video if f.height <= 480]
        if below:
            return max(below, key=lambda f: f.height)
        return min(video, key=lambda f: f.height)

    def _apply_3gp_quality(self) -> None:
        """Restrict the source menu to <=480p and select 480p."""
        if self._video_info is None or self._video_preview is None:
            return
        video = [f for f in self._video_info.formats
                 if f.kind == "video_height" and f.height and f.height <= 480]
        if not video:
            video = [f for f in self._video_info.formats
                     if f.kind == "video_height" and f.height]
        target = self._pick_3gp_format()
        if not video or target is None:
            return
        labels = [f.display_label for f in video] + [AUDIO_QUALITY_LABEL]
        if target.display_label not in labels:
            target = video[0]
        menu = self._video_preview._quality_menu
        menu.configure(values=labels)
        menu.set(target.display_label)
        self._video_preview._handle_quality_change(target.display_label)

    def _restore_quality_after_3gp(self) -> None:
        """Re-show all qualities and restore the pre-3GP selection."""
        previous = self._pre_3gp_label
        self._pre_3gp_label = None
        if self._video_info is None or self._video_preview is None:
            return
        labels = [f.display_label for f in self._video_info.formats]
        if not labels:
            return
        menu = self._video_preview._quality_menu
        menu.configure(values=labels)
        label = previous if previous in labels else labels[0]
        menu.set(label)
        self._video_preview._handle_quality_change(label)

    def _update_convert_controls_state(self) -> None:
        mode = self._output_mode()
        self.quality_menu.configure(
            state="normal" if "mp4" in exports.MODES[mode] else "disabled")
        self.delete_original_check.configure(
            state="normal" if mode not in (exports.ORIGINAL, exports.AUDIO) else "disabled")
        if self._video_preview is not None:
            menu = self._video_preview._quality_menu
            if not self._convert_3gp:
                labels = [fmt.display_label for fmt in self._video_info.formats]
                menu.configure(values=labels)
                selection = menu.get()
                if mode == exports.AUDIO:
                    selection = AUDIO_QUALITY_LABEL
                elif selection not in labels or selection == AUDIO_QUALITY_LABEL:
                    selection = next((label for label in labels if label != AUDIO_QUALITY_LABEL),
                                     AUDIO_QUALITY_LABEL)
                if selection in labels:
                    menu.set(selection)
                    self._video_preview._handle_quality_change(selection)

    def _output_mode(self) -> str:
        return self.output_menu.get() or exports.PREMIERE

    def _output_settings(self, fmt):
        mode = self._output_mode()
        audio = mode == exports.AUDIO or (mode == exports.ORIGINAL and fmt and fmt.is_audio)
        formats = () if audio else exports.MODES[mode]
        height = fmt.height if fmt and not fmt.is_audio else None
        selector = fmt.as_selector() if fmt else "bestvideo+bestaudio/best"
        return formats, bool(audio), height, selector

    def _get_preset(self):
        """Return the :class:`QualityPreset` currently selected in the UI."""
        from ..converter import get_preset_by_label
        return get_preset_by_label(self.quality_menu.get())

    def _on_delete_original_toggle(self) -> None:
        """Toggle the delete-original flag when the checkbox is clicked."""
        self._delete_original = (self.delete_original_check.get() == 1)
        self.persist_settings()

    def _destination_folder(self) -> str:
        return self.folder_var.get().strip() or self._default_folder

    def _open_folder(self) -> None:
        from ..utils import ensure_subfolder, open_folder

        try:
            target = self._last_output_folder or ensure_subfolder(
                self._destination_folder(), "videos")
            open_folder(target)
        except (OSError, ValueError) as exc:
            self._show_error("Cannot open folder", str(exc))

    def _show_error(self, title: str, message: str) -> None:
        messagebox.showerror(title, message)

    # ------------------------------------------------------------------
    # Worker -> queue -> main thread event loop (download events only)
    # ------------------------------------------------------------------

    def _poll_events(self) -> None:
        try:
            while True:
                event = self._event_queue.get_nowait()
                self._handle_event(event)
        except queue.Empty:
            pass
        finally:
            self.after(POLL_INTERVAL_MS, self._poll_events)

    def _handle_event(self, event: dict) -> None:
        event_type = event.get("type")
        # Fetch events (internal, prefixed with underscore). Check the
        # generation to discard stale results from a previous fetch.
        if event_type == "_fetch_success":
            if event.get("generation") == self._fetch_generation:
                self._on_fetch_success(event["info"])
            return
        if event_type == "_fetch_error":
            if event.get("generation") == self._fetch_generation:
                self._on_fetch_error(event["error"])
            return
        job_id = event.get("job_id")
        run = self._active_jobs.get(job_id)
        if run is None:
            return
        visible = job_id == next(iter(self._active_jobs))
        # Download info (what yt-dlp actually picked).
        if event_type == "download_info":
            target = event.get("target", "?")
            actual = event.get("actual", "?")
            codec = event.get("codec", "?")
            ext = event.get("ext", "?")
            fmt_id = event.get("format_id", "?")
            self.log_view.append(
                f"  Selected: {actual} ({codec}, .{ext}) "
                f"[target: {target}, format: {fmt_id}]", "info")
            return
        if event_type in (DownloadEvents.PROGRESS, DownloadEvents.CONVERSION_PROGRESS):
            if run.cancelling:
                return
            run.progress = event.get("progress") or 0
            self._update_queue_progress(job_id, run)
            if visible:
                if event_type == DownloadEvents.PROGRESS:
                    self._on_progress(event)
                else:
                    self._on_conversion_progress(event)
        elif event_type == DownloadEvents.VIDEO_DONE:
            self.log_view.append(f"Downloaded: {event.get('filepath')}", "success")
            if not run.cancelling:
                needs_export = bool(run.job.formats or run.job.audio)
                run.phase = "Checking output" if needs_export else "Finishing"
                run.progress = 0 if needs_export else 1
                self._advance_queue()
        elif event_type == DownloadEvents.CONVERSION_WAITING:
            if not run.cancelling:
                run.lane = event["lane"]
                run.conversion_ready = event["ready"]
                run.phase = "Waiting to convert"
                self._advance_queue()
        elif event_type == DownloadEvents.CONVERSION_RELEASED:
            run.lane = None
            run.conversion_ready = None
            run.phase = "Finishing"
            self._advance_queue()
        elif event_type == DownloadEvents.CONVERSION_START:
            if run.cancelling:
                return
            run.phase = "Converting"
            run.progress = 0
            if visible:
                self._show_active_progress()
            self.log_view.append(f"Converting {run.job.title} to {event.get('encoder', '')}", "info")
            self._advance_queue()
        elif event_type == DownloadEvents.CONVERSION_DONE:
            for output in event.get("output_paths") or [event.get("output_path", "")]:
                self.log_view.append(f"  Exported: {output}", "success")
        elif event_type == DownloadEvents.CONVERSION_SKIPPED:
            self.log_view.append(f"  No conversion needed ({event.get('reason', '')})", "muted")
        elif event_type == DownloadEvents.CONVERSION_FAILED:
            run.failed = True
            error = sanitize_log_text(event.get("error", ""))
            self.log_view.append(f"Export failed for {run.job.title}: {error}", "error")
        elif event_type == DownloadEvents.FINISHED:
            if run.failed:
                self._end_job(job_id, "warning", "Export failed", failed=True)
            else:
                self.log_view.append(f"Finished: {run.job.title}", "success")
                self._end_job(job_id, "success", "Download Complete")
        elif (event_type == DownloadEvents.CANCELLED or
              (event_type == DownloadEvents.ERROR and run.cancelling)):
            self.log_view.append(f"Cancelled: {run.job.title}", "warning")
            self._end_job(job_id, "warning", "Cancelled")
        elif event_type == DownloadEvents.ERROR:
            error = sanitize_log_text(event.get("error", ""))
            self.log_view.append(f"Download failed for {run.job.title}: {error}", "error")
            self._end_job(job_id, "error", "Download failed", failed=True)

    def _on_conversion_progress(self, event: dict) -> None:
        progress = event.get("progress", 0)
        info = event.get("info", "")
        self.progress.set(progress)
        self.percent_label.configure(text=f"{progress * 100:.0f}%")
        self.eta_label.configure(text=info)

    def _on_progress(self, event: dict) -> None:
        from ..utils import (format_speed, format_eta_clock, format_bytes,
                             SpeedSmoother)
        progress = event.get("progress") or 0
        self.progress.set(progress)
        self.percent_label.configure(text=f"{progress * 100:.0f}%")
        # Smoothed speed (3-second rolling average) so the readout
        # doesn't jump around with network jitter.
        smoother = getattr(self, "_speed_smoother", None)
        if smoother is None:
            smoother = self._speed_smoother = SpeedSmoother()
        smoother.update(event.get("speed") or 0)
        self.speed_label.configure(text=format_speed(smoother.value()))
        downloaded = event.get("downloaded_bytes") or 0
        total = event.get("total_bytes") or 0
        self.size_label.configure(
            text=f"{format_bytes(downloaded)} / {format_bytes(total)}")
        # Remaining time, derived from the smoothed speed (stable,
        # clock-formatted) rather than yt-dlp's raw per-tick ETA.
        remaining_bytes = max(total - downloaded, 0)
        if total > 0 and remaining_bytes > 0 and smoother.value() > 0:
            remaining_s = remaining_bytes / smoother.value()
        elif total > 0 and remaining_bytes <= 0:
            remaining_s = 0.0
        else:
            remaining_s = event.get("eta") or 0
        self.eta_label.configure(text=format_eta_clock(remaining_s))
