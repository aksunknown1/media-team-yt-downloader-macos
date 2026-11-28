"""
Playlist Downloader tab (fetch-first workflow)
==============================================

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

In READY, a :class:`PlaylistPreview` is shown with one row per video,
each with a checkbox. The user can deselect videos they don't want,
then click Download to download only the selected ones.

Quality selection is shared across all videos in a playlist (one
dropdown applies to every video). The available qualities come from
the *first* video in the playlist - good enough for most cases since
playlists are usually homogeneous.
"""

from __future__ import annotations

import os
import queue
import threading
from tkinter import filedialog, messagebox, StringVar
from typing import Optional

import customtkinter as ctk

from ..components import (
    Card, LogView, PlaylistPreview, ScrollableContainer, StatusPill,
)
from ..components.playlist_preview import ROW_THUMB_SIZE
from ..downloader import Downloader, DownloadEvents
from ..metadata import AUDIO_QUALITY_LABEL, PlaylistEntry, PlaylistInfo, fetch_playlist_info
from ..theme import (
    COLOR_ACCENT,
    COLOR_ACCENT_HOVER,
    COLOR_BORDER,
    COLOR_BG,
    COLOR_ERROR,
    COLOR_ERROR_HOVER,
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
    QUALITY_COLORS,
    RADIUS_BUTTON,
    RADIUS_INPUT,
)
from ..thumbnail import ThumbnailLoader
from ..utils import (
    default_download_dir,
    format_bytes,
    format_eta,
    format_speed,
    is_playlist_url,
    is_valid_youtube_url,
    is_writable_folder,
    sanitize_log_text,
    truncate_text,
)

from .. import exports
from ..components.workspace import disclosure, workspace_heading

POLL_INTERVAL_MS = 100


class PlaylistTab(ctk.CTkFrame):
    """UI tab for downloading playlists (fetch-first workflow)."""

    def __init__(self, master: ctk.CTkBaseClass) -> None:
        super().__init__(master, fg_color="transparent")
        self._thumbnail_loader: Optional[ThumbnailLoader] = None

        # Download state.
        self._downloader: Optional[Downloader] = None
        self._worker: Optional[threading.Thread] = None
        self._last_output_folder: Optional[str] = None
        self._event_queue: queue.Queue[dict] = queue.Queue()

        # Metadata fetch state.
        self._fetch_worker: Optional[threading.Thread] = None
        self._playlist_info: Optional[PlaylistInfo] = None
        self._playlist_preview: Optional[PlaylistPreview] = None
        # Fetch generation counter for stale-result detection.
        self._fetch_generation: int = 0
        # Selected indices (1-based) tracked here so we can read them
        # when Download is clicked, even if the preview was rebuilt.
        self._selected_indices: set[int] = set()
        # Source quality selected before 3GP mode was enabled.
        self._pre_3gp_label: Optional[str] = None
        # Event used to cancel the in-flight metadata subprocess.
        self._fetch_cancel_event: Optional[threading.Event] = None
        # Suppress settings writes while restoring saved values.
        self._settings_loading = False

        # Per-video progress prefix tracker (so progress updates don't
        # have to re-parse the status string).
        self._current_video_prefix: str = ""
        self._playlist_total: int = 0
        self._playlist_done: int = 0
        self._download_count: int = 0  # tracks downloaded (not yet converted)
        # Track failed items (download failures + conversion failures)
        # so the user can see them and retry. Each item is a dict with
        # title, url, error, and type ("download" or "conversion").
        self._failed_items: list[dict] = []

        self._build_ui()
        self.after(POLL_INTERVAL_MS, self._poll_events)

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        # Wrap all 4 cards in a scrollable container so that if the
        # window is too small, the user can scroll to reach the
        # progress and log cards.
        self._scroll = ScrollableContainer(self)
        self._scroll.grid(row=0, column=0, sticky="nsew")
        container = self._scroll.content
        workspace_heading(container, "Playlist", "Preview the playlist and choose which videos to download.")

        # === Card 1: Setup ============================================
        setup_card = Card(container, title="Source")
        setup_card.pack(fill="x", pady=(0, GAP_SECTION))

        # URL row
        url_row = ctk.CTkFrame(setup_card.content, fg_color="transparent")
        url_row.grid(row=0, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        url_row.columnconfigure(1, weight=1)
        ctk.CTkLabel(url_row, text="Playlist URL", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        self.url_entry = ctk.CTkEntry(
            url_row,
            placeholder_text="https://www.youtube.com/playlist?list=...",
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
        self.url_entry.bind("<Return>", lambda _event: self.fetch_btn.invoke())

        output_card = Card(container, title="Output")

        # Folder row
        folder_row = ctk.CTkFrame(output_card.content, fg_color="transparent")
        folder_row.grid(row=1, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        folder_row.columnconfigure(0, weight=1)
        ctk.CTkLabel(folder_row, text="Save to folder", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
        self.folder_var = StringVar(value=default_download_dir())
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

        # Quality row (shared across all videos in the playlist)
        quality_row = ctk.CTkFrame(output_card.content, fg_color="transparent")
        quality_row.grid(row=2, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        ctk.CTkLabel(quality_row, text="Source quality ceiling",
                     font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        # The quality menu is empty until the user fetches a playlist,
        # because the available qualities depend on the videos.
        self.quality_menu = ctk.CTkOptionMenu(
            quality_row,
            values=["Best available", AUDIO_QUALITY_LABEL],
            height=HEIGHT_INPUT, corner_radius=RADIUS_INPUT,
            fg_color=COLOR_SURFACE_HOVER, button_color=COLOR_BORDER,
            button_hover_color=COLOR_ACCENT, text_color=COLOR_TEXT,
            font=FONT_BODY,
            dropdown_fg_color=COLOR_SURFACE_HOVER,
            command=self._on_quality_selected,
        )
        self.quality_menu.set("Best available")
        self.quality_menu.grid(row=1, column=0, sticky="w")
        # Internal FormatChoice currently selected.
        self._selected_format = None
        # Available formats for the fetched playlist (set on fetch).
        self._available_formats: list = []

        # Quality chip + hint
        chip_row = ctk.CTkFrame(quality_row, fg_color="transparent")
        chip_row.grid(row=1, column=1, sticky="w", padx=(12, 0))
        self.quality_chip = ctk.CTkLabel(
            chip_row, text="",
            fg_color=QUALITY_COLORS["best"],
            corner_radius=999, height=14, width=14,
        )
        self.quality_chip.pack(side="left", padx=(0, 6))
        self.quality_hint_label = ctk.CTkLabel(
            chip_row, text="best", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED,
        )
        self.quality_hint_label.pack(side="left")

        # Cookies file row - lets the user upload a .txt cookies file.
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
        convert_row.grid(row=4, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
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
        self.conversion_quality_menu = ctk.CTkOptionMenu(
            convert_row, values=[p.label for p in QUALITY_PRESETS], width=150,
            height=HEIGHT_INPUT, fg_color=COLOR_SURFACE_HOVER,
            button_color=COLOR_BORDER, button_hover_color=COLOR_ACCENT,
            dropdown_fg_color=COLOR_SURFACE_HOVER, font=FONT_BODY)
        self.conversion_quality_menu.set(QUALITY_PRESETS[DEFAULT_PRESET_INDEX].label)
        self.conversion_quality_menu.grid(row=1, column=1, sticky="w", padx=(0, 12))

        self.delete_original_check = ctk.CTkCheckBox(
            convert_row, text="Remove source after export",
            command=self._on_delete_original_toggle, font=FONT_SMALL,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT, border_color=COLOR_BORDER)
        self.delete_original_check.grid(row=1, column=2, sticky="w")
        self.delete_original_check.select()
        self._delete_original = True
        self._convert_3gp = False
        disclosure(setup_card.content, "cookies", cookies_row, 1)

        ctk.CTkLabel(convert_row, text="Parallel downloads",
                     font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=2, column=0, sticky="w", pady=(8, 0))
        self.parallel_menu = ctk.CTkOptionMenu(
            convert_row,
            values=["1", "2", "3", "5"],
            width=90,
            height=HEIGHT_INPUT, corner_radius=RADIUS_INPUT,
            fg_color=COLOR_SURFACE_HOVER, button_color=COLOR_BORDER,
            button_hover_color=COLOR_ACCENT, text_color=COLOR_TEXT,
            font=FONT_BODY,
            dropdown_fg_color=COLOR_SURFACE_HOVER,
            command=self._on_parallel_change,
        )
        self.parallel_menu.set("5")
        self.parallel_menu.grid(row=2, column=1, sticky="w", pady=(8, 0))
        ctk.CTkLabel(convert_row, text="files at once",
                     font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED).grid(
            row=2, column=2, sticky="w", padx=(6, 0), pady=(8, 0))
        self._parallel = 5

        # Action buttons
        button_row = ctk.CTkFrame(self, fg_color="transparent")
        button_row.grid(row=1, column=0, sticky="ew", pady=(12, 0))
        self.download_btn = ctk.CTkButton(
            button_row, text="Download selected",
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff", font=FONT_BODY_BOLD,
            state="disabled", command=self._start_download,
        )
        self.download_btn.pack(side="left", padx=(0, 8))
        self.cancel_btn = ctk.CTkButton(
            button_row, text="Cancel",
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_SURFACE_HOVER, hover_color=COLOR_BORDER,
            text_color=COLOR_ERROR, font=FONT_BODY_BOLD,
            state="disabled", command=self._cancel_download,
        )
        self.cancel_btn.pack(side="left", padx=(0, 8))
        # Open folder button - opens the playlist/ subfolder.
        self.open_folder_btn = ctk.CTkButton(
            button_row, text="Open folder",
            height=HEIGHT_BUTTON, corner_radius=RADIUS_BUTTON,
            fg_color=COLOR_SURFACE_HOVER, hover_color=COLOR_BORDER,
            text_color=COLOR_TEXT, font=FONT_BODY_BOLD,
            command=self._open_folder,
        )
        self.open_folder_btn.pack(side="left")

        # === Card 2: Preview (initially empty) ========================
        self.preview_card = Card(container, title="Playlist preview")
        self.preview_card.pack(fill="x", pady=(0, GAP_SECTION))
        self._preview_empty_label = ctk.CTkLabel(
            self.preview_card.content,
            text="Fetch a playlist to view and select its videos.",
            font=FONT_BODY, text_color=COLOR_TEXT_MUTED,
        )
        self._preview_empty_label.pack(pady=(10, 10))
        output_card.pack(fill="x", pady=(0, GAP_SECTION))

        # === Card 3: Overall + current video progress =================
        progress_card = Card(container, title="Download activity")
        progress_card.pack(fill="x", pady=(0, GAP_SECTION))

        top_row = ctk.CTkFrame(progress_card.content, fg_color="transparent")
        top_row.grid(row=0, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        top_row.columnconfigure(1, weight=1)
        self.counter_pill = StatusPill(top_row, text="0 / 0", status="ready")
        self.counter_pill.grid(row=0, column=0, sticky="w")
        self.overall_status_label = ctk.CTkLabel(
            top_row, text="No playlist loaded.", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED)
        self.overall_status_label.grid(row=0, column=1, sticky="e")

        # Show Failed + Retry Failed buttons (top-right of progress card).
        # Hidden until a download completes with failures.
        self.show_failed_btn = ctk.CTkButton(
            top_row, text="Show Failed", width=90,
            height=26, corner_radius=6,
            fg_color=COLOR_ERROR_HOVER, hover_color=COLOR_ERROR,
            text_color="#ffffff", font=FONT_SMALL,
            state="disabled", command=self._show_failed,
        )
        self.show_failed_btn.grid(row=0, column=2, sticky="e", padx=(8, 0))
        self.retry_failed_btn = ctk.CTkButton(
            top_row, text="Retry Failed", width=90,
            height=26, corner_radius=6,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT_HOVER,
            text_color="#ffffff", font=FONT_SMALL,
            state="disabled", command=self._retry_failed,
        )
        self.retry_failed_btn.grid(row=0, column=3, sticky="e", padx=(4, 0))

        self.overall_progress = ctk.CTkProgressBar(
            progress_card.content, height=10, corner_radius=6,
            progress_color=COLOR_ACCENT, fg_color=COLOR_SURFACE_HOVER,
        )
        self.overall_progress.set(0)
        self.overall_progress.grid(row=1, column=0, sticky="ew")

        # === Downloading section (shows the video currently being downloaded) ===
        self.dl_title_label = ctk.CTkLabel(
            progress_card.content, text="Idle.", font=FONT_BODY_BOLD,
            text_color=COLOR_TEXT, anchor="w",
        )
        self.dl_title_label.grid(row=2, column=0, sticky="ew",
                                  pady=(GAP_ELEMENT, 4))
        self.dl_progress = ctk.CTkProgressBar(
            progress_card.content, height=8, corner_radius=4,
            progress_color=COLOR_ACCENT, fg_color=COLOR_SURFACE_HOVER,
        )
        self.dl_progress.set(0)
        self.dl_progress.grid(row=3, column=0, sticky="ew", pady=(0, 4))

        dl_stats = ctk.CTkFrame(progress_card.content, fg_color="transparent")
        dl_stats.grid(row=4, column=0, sticky="ew")
        dl_stats.columnconfigure(1, weight=1)
        self.dl_percent_label = ctk.CTkLabel(
            dl_stats, text="0%", font=FONT_SMALL, text_color=COLOR_TEXT)
        self.dl_percent_label.grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.dl_speed_label = ctk.CTkLabel(
            dl_stats, text="0 B/s", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED)
        self.dl_speed_label.grid(row=0, column=1, sticky="w", padx=(0, 12))
        self.dl_size_label = ctk.CTkLabel(
            dl_stats, text="-- / --", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED)
        self.dl_size_label.grid(row=0, column=2, sticky="w", padx=(0, 12))
        self.dl_eta_label = ctk.CTkLabel(
            dl_stats, text="--:--", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED)
        self.dl_eta_label.grid(row=0, column=3, sticky="w")

        # === Converting section (shows the video currently being converted) ===
        self.cv_title_label = ctk.CTkLabel(
            progress_card.content, text="Idle.", font=FONT_BODY_BOLD,
            text_color=COLOR_TEXT, anchor="w",
        )
        self.cv_title_label.grid(row=5, column=0, sticky="ew",
                                  pady=(GAP_ELEMENT, 4))
        self.cv_progress = ctk.CTkProgressBar(
            progress_card.content, height=8, corner_radius=4,
            progress_color=COLOR_ACCENT, fg_color=COLOR_SURFACE_HOVER,
        )
        self.cv_progress.set(0)
        self.cv_progress.grid(row=6, column=0, sticky="ew", pady=(0, 4))

        cv_stats = ctk.CTkFrame(progress_card.content, fg_color="transparent")
        cv_stats.grid(row=7, column=0, sticky="ew")
        cv_stats.columnconfigure(1, weight=1)
        self.cv_percent_label = ctk.CTkLabel(
            cv_stats, text="0%", font=FONT_SMALL, text_color=COLOR_TEXT)
        self.cv_percent_label.grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.cv_encoder_label = ctk.CTkLabel(
            cv_stats, text="", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED)
        self.cv_encoder_label.grid(row=0, column=1, sticky="w", padx=(0, 12))
        self.cv_info_label = ctk.CTkLabel(
            cv_stats, text="--:--", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED)
        self.cv_info_label.grid(row=0, column=2, sticky="w")

        # === Card 4: Log ==============================================
        log_card = Card(container)
        log_card.pack(fill="x")
        self.log_view = LogView(log_card.content, height=140)
        self.log_view.grid(row=1, column=0, sticky="ew")
        disclosure(log_card.content, "activity log", self.log_view, 0)

    # ------------------------------------------------------------------
    # Persisted settings
    # ------------------------------------------------------------------

    def apply_settings(self, data: dict) -> None:
        """Restore saved folder/cookies/conversion options."""
        self._settings_loading = True
        try:
            folder = (data.get("playlist_folder") or data.get("folder") or "").strip()
            if folder:
                self.folder_var.set(folder)
            cookies = (data.get("playlist_cookies")
                       or data.get("cookies") or "").strip()
            if cookies:
                self.cookies_file_var.set(cookies)

            from ..converter import QUALITY_PRESETS
            preset = data.get("playlist_preset", data.get("quality_preset"))
            if preset in [p.label for p in QUALITY_PRESETS]:
                self.conversion_quality_menu.set(preset)

            parallel = str(data.get("parallel_downloads", 5))
            if parallel in ("1", "2", "3", "5"):
                self.parallel_menu.set(parallel)
            try:
                self._parallel = int(self.parallel_menu.get())
            except ValueError:
                self._parallel = 1

            mode = exports.saved_mode(data, "playlist")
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
                playlist_folder=self.folder_var.get().strip(),
                playlist_cookies=self.cookies_file_var.get().strip(),
                playlist_preset=self.conversion_quality_menu.get(),
                playlist_output=self.output_menu.get(),
                delete_original=self._delete_original,
                parallel_downloads=self._parallel,
            )
        except Exception:  # noqa: BLE001 — settings must never crash the UI
            pass

    # ------------------------------------------------------------------
    # Lazy thumbnail loader accessor
    # ------------------------------------------------------------------

    def _get_thumbnail_loader(self) -> ThumbnailLoader:
        if self._thumbnail_loader is None:
            root = self.winfo_toplevel()
            # Playlist rows are 96x54 (not the video-preview 160x90) —
            # use the matching size so rows don't expand on load.
            self._thumbnail_loader = ThumbnailLoader(
                root, default_size=ROW_THUMB_SIZE)
        return self._thumbnail_loader

    # ------------------------------------------------------------------
    # Quality change
    # ------------------------------------------------------------------

    def _on_quality_change(self, choice: str) -> None:
        # Guard: don't try to look up formats if we haven't fetched yet
        # (the menu starts with a "Best available" placeholder).
        if not getattr(self, "_available_formats", None):
            return
        for fmt in self._available_formats:
            if fmt.display_label == choice or fmt.label == choice:
                self._selected_format = fmt
                # Update chip color based on the format's tier.
                if fmt.kind == "best":
                    color = QUALITY_COLORS["best"]
                elif fmt.kind == "audio":
                    color = QUALITY_COLORS["audio"]
                elif fmt.kind == "video_height":
                    if fmt.height and fmt.height >= 1440:
                        color = QUALITY_COLORS["best"]
                    elif fmt.height and fmt.height >= 1080:
                        color = QUALITY_COLORS["1080p"]
                    else:
                        color = QUALITY_COLORS["720p"]
                else:
                    color = COLOR_ACCENT
                self.quality_chip.configure(fg_color=color)
                self.quality_hint_label.configure(text=fmt.label.lower())
                return

    # ------------------------------------------------------------------
    # Fetch flow
    # ------------------------------------------------------------------

    def _start_fetch(self) -> None:
        url = self.url_entry.get().strip()
        if not is_valid_youtube_url(url):
            self._show_error("Invalid URL",
                             "Please enter a valid YouTube playlist URL.")
            return
        # Clean the URL (strip start_radio, pp, and other params).
        from ..utils import clean_youtube_url
        url = clean_youtube_url(url)
        if not is_playlist_url(url):
            if not messagebox.askyesno(
                "Not a playlist URL",
                "This URL doesn't look like a playlist. "
                "Fetch it as a single-video playlist anyway?",
            ):
                return

        # Bump generation so stale fetch results are discarded.
        self._fetch_generation += 1
        current_gen = self._fetch_generation
        self._clear_preview()
        self._playlist_info = None
        self._failed_items.clear()
        self.show_failed_btn.configure(state="disabled")
        self.retry_failed_btn.configure(state="disabled")
        self.preview_card._title_label.configure(text="Playlist preview")
        self._pre_3gp_label = None
        # Reset quality menu to placeholder until fetch completes.
        self._available_formats = []
        self.quality_menu.configure(values=["Best available", AUDIO_QUALITY_LABEL])
        self.quality_menu.set(AUDIO_QUALITY_LABEL if self.output_menu.get() == exports.AUDIO
                              else "Best available")
        self.fetch_btn.configure(state="disabled", text="Fetching...")
        self.download_btn.configure(state="disabled")
        # Enable Cancel so the user can abort a slow/stuck fetch.
        self.cancel_btn.configure(state="normal")
        self.counter_pill.set_status("info", "Fetching")
        self.overall_status_label.configure(text="Reading playlist...")
        self.log_view.append(f"Fetching playlist: {url}", "info")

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
        """Fetch the playlist once. A quality ceiling applies per item."""
        try:
            info = fetch_playlist_info(url, cookies_file=cookies_file,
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

    def _on_fetch_success(self, info: PlaylistInfo) -> None:
        self._playlist_info = info
        self.preview_card._title_label.configure(
            text=truncate_text(info.title, max_length=56))
        self.fetch_btn.configure(state="normal", text="Fetch")
        # Disable Cancel - it only applies during fetch or download.
        self.cancel_btn.configure(state="disabled")

        if info.total_count == 0:
            self.counter_pill.set_status("warning", "Empty")
            self.overall_status_label.configure(text="Playlist is empty.")
            self.log_view.append("Playlist is empty.", "warning")
            return

        self.download_btn.configure(state="normal")
        self.counter_pill.set_status(
            "info", f"0 / {info.total_count}")
        self.overall_status_label.configure(
            text=f"{info.total_count} videos - "
                 f"total {info.total_duration_label}")
        self.log_view.append(
            f"  Found {info.total_count} video(s) - "
            f"total duration {info.total_duration_label}", "success")
        # If exactly 100 videos were found, warn the user — YouTube
        # Mix playlists and some private playlists are capped at 100
        # by YouTube's API. yt-dlp can't override this.
        if info.total_count == 100:
            self.log_view.append(
                "  Note: exactly 100 videos found. If the playlist has "
                "more, it may be a YouTube Mix (capped at 100 by "
                "YouTube) or a private playlist requiring cookies.",
                "warning")

        # Playlists can mix SD and 4K. Do not let the first video's
        # resolution hide ceiling choices for the rest of the list.
        from ..metadata import curate_formats
        self._available_formats = curate_formats([
            {"vcodec": "h264", "height": 2160}, {"vcodec": "none"},
        ])
        format_labels = [f.display_label for f in self._available_formats]
        self.quality_menu.configure(values=format_labels)
        self.quality_menu.set(format_labels[0])
        self._selected_format = self._available_formats[0]
        # Trigger chip + hint update.
        self._on_quality_change(format_labels[0])

        # If 3GP was enabled before fetching, switch to the 480p ceiling
        # now that the real format list is known.
        if self._convert_3gp:
            self._pre_3gp_label = format_labels[0]
            self._apply_3gp_quality()
        self._update_convert_controls_state()

        # Build the preview component.
        # Tear down any previous preview, then hide the empty-state
        # label before adding the new preview so they don't both show.
        if self._playlist_preview is not None:
            self._playlist_preview.destroy()
            self._playlist_preview = None
        if self._preview_empty_label is not None:
            self._preview_empty_label.pack_forget()

        self._playlist_preview = PlaylistPreview(
            self.preview_card.content,
            playlist_info=info,
            thumbnail_loader=self._get_thumbnail_loader(),
            on_selection_change=self._on_selection_change,
        )
        self._playlist_preview.pack(fill="both", expand=True, pady=(8, 16))

    def _on_fetch_error(self, error: str) -> None:
        self.fetch_btn.configure(state="normal", text="Fetch")
        self.cancel_btn.configure(state="disabled")
        self.counter_pill.set_status("error", "Fetch failed")
        self.overall_status_label.configure(text="Fetch failed.")
        self.log_view.append(f"Fetch error: {sanitize_log_text(error)}",
                             "error")

    def _on_selection_change(self, selected: set[int]) -> None:
        self._selected_indices = selected
        # Don't update download button state during an active download
        # — this prevents the user from starting a second concurrent
        # download while the first is still running.
        if self._worker is not None and self._worker.is_alive():
            return
        # Update the Download button label and state to reflect the count.
        # Disable the button when 0 videos are selected so the user
        # gets clear feedback that there's nothing to download.
        if self._playlist_info is not None:
            if selected:
                self.download_btn.configure(
                    state="normal",
                    text=f"Download selected ({len(selected)})")
                self.counter_pill.set_status(
                    "info",
                    f"{len(selected)} / {self._playlist_info.total_count}")
            else:
                self.download_btn.configure(
                    state="disabled",
                    text="Download selected (0)")
                self.counter_pill.set_status(
                    "warning",
                    f"0 / {self._playlist_info.total_count}")

    def _clear_preview(self) -> None:
        if self._playlist_preview is not None:
            self._playlist_preview.destroy()
            self._playlist_preview = None
        # Re-show the empty-state label.
        if (self._preview_empty_label is None
                or not self._preview_empty_label.winfo_exists()):
            self._preview_empty_label = ctk.CTkLabel(
                self.preview_card.content,
                text="Fetch a playlist to view and select its videos.",
                font=FONT_BODY, text_color=COLOR_TEXT_MUTED,
            )
        self._preview_empty_label.pack(pady=(20, 20))

    # ------------------------------------------------------------------
    # Download flow
    # ------------------------------------------------------------------

    def _start_download(self) -> None:
        if self._playlist_info is None or self._playlist_preview is None:
            return
        folder = self.folder_var.get().strip()
        if not is_writable_folder(folder):
            self._show_error("Invalid folder",
                             "Please choose a valid, writable folder.")
            return
        self.persist_settings()
        if not self._selected_indices:
            self._show_error("No videos selected",
                             "Please select at least one video to download.")
            return

        # Auto-create a "playlist" subfolder, then a subfolder inside it
        # named after the playlist title. This keeps each playlist's
        # downloads in its own folder:
        #   <parent>/playlist/<playlist-name>/
        try:
            dest_folder = self._playlist_output_folder(folder)
        except ValueError as exc:
            self._show_error("Invalid folder", str(exc))
            return
        except OSError as exc:
            self._show_error(
                "Cannot create folder",
                f"Could not create playlist subfolder: {exc}")
            return

        # Build the list of selected entries, preserving order.
        selected_entries = [
            entry for entry in self._playlist_info.entries
            if entry.index in self._selected_indices
        ]
        if not selected_entries:
            return

        fmt = self._selected_format
        formats, is_audio, height, selector = self._output_settings(fmt)

        self._playlist_total = len(selected_entries)
        self._playlist_done = 0
        self._download_count = 0
        self._current_video_prefix = ""
        self._failed_items = []  # clear old failures
        # Hide the failed buttons at the start of a fresh download.
        self.show_failed_btn.configure(state="disabled")
        self.retry_failed_btn.configure(state="disabled")
        self.overall_progress.set(0)
        self.dl_progress.set(0)
        self.dl_percent_label.configure(text="0%")
        self.dl_speed_label.configure(text="0 B/s")
        self.dl_size_label.configure(text="-- / --")
        self.dl_eta_label.configure(text="--:--")
        self.dl_title_label.configure(text="Preparing...")
        self.cv_progress.set(0)
        self.cv_percent_label.configure(text="0%")
        self.cv_encoder_label.configure(text="")
        self.cv_info_label.configure(text="--:--")
        self.cv_title_label.configure(text="Waiting for download...")
        self.counter_pill.set_status(
            "downloading", f"0 / {self._playlist_total} processed")
        self.log_view.clear()
        self.log_view.append(
            f"Starting download of {self._playlist_total} of "
            f"{self._playlist_info.total_count} videos", "info")
        self.log_view.append(f"  Quality: {fmt.label if fmt else 'best'}",
                             "muted")
        self.log_view.append(f"  Destination: {dest_folder}", "muted")
        if not is_audio and height and height > 1080:
            self.log_view.append(
                f"  Note: {height}p may need VP9→H.264 conversion for "
                f"Premiere Pro (per-video)", "muted")
        self._run_exports = bool(formats)
        self._run_parallel = self._parallel
        self._set_busy(True)
        cookies_file = self._get_cookies_file()
        self._downloader = Downloader(
            event_callback=self._event_queue.put,
            cookies_file=cookies_file, output_formats=formats,
            source_label=exports.source_label(self.output_menu.get(), is_audio, height),
        )
        if not formats:
            # Conversion disabled — plain downloads, no post-processing.
            self._worker = threading.Thread(
                target=self._downloader.download_playlist_with_selection,
                args=(selected_entries, dest_folder,
                      selector if not is_audio else "bestaudio/best",
                      is_audio, self._parallel),
                daemon=True,
            )

        else:
            self._worker = threading.Thread(
                target=self._downloader.download_playlist_premiere_ready,
                args=(selected_entries, dest_folder, height, is_audio,
                      self._get_preset(), self._delete_original,
                      False, self._parallel),
                daemon=True,
            )
        self._last_output_folder = dest_folder
        self._worker.start()

    def _cancel_download(self) -> None:
        # If a download is in progress, cancel it.
        if (self._downloader is not None and self._worker is not None
                and self._worker.is_alive()):
            self.log_view.append("Cancelling after the current video...",
                                 "warning")
            self.dl_title_label.configure(text="Cancelling...")
            self._downloader.cancel()
            return
        # If a fetch is in progress, terminate the yt-dlp subprocess and
        # discard its result. Clearing _fetch_worker lets the user start
        # a new fetch immediately.
        if (self._fetch_worker is not None
                and self._fetch_worker.is_alive()):
            self._fetch_generation += 1
            if self._fetch_cancel_event is not None:
                self._fetch_cancel_event.set()
            self._fetch_worker = None
            self.fetch_btn.configure(state="normal", text="Fetch")
            self.cancel_btn.configure(state="disabled")
            self.counter_pill.set_status("warning", "Cancelled")
            self.overall_status_label.configure(text="Fetch cancelled.")
            self.log_view.append("Fetch cancelled.", "warning")
            return

    def request_cancel(self) -> None:
        if (self._downloader is not None and self._worker is not None
                and self._worker.is_alive()):
            self._downloader.cancel()
        if self._fetch_cancel_event is not None:
            self._fetch_cancel_event.set()

    # ------------------------------------------------------------------
    # UI helpers
    # ------------------------------------------------------------------

    def _browse_folder(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.folder_var.get())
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

    def _on_quality_selected(self, label: str) -> None:
        self._on_quality_change(label)
        self._sync_output_to_quality(label == AUDIO_QUALITY_LABEL)

    def _sync_output_to_quality(self, is_audio: bool) -> None:
        mode = self.output_menu.get()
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
            self._pre_3gp_label = self.quality_menu.get()
            self._apply_3gp_quality()
        elif was_phone and not self._convert_3gp:
            self._restore_quality_after_3gp()
        self._update_convert_controls_state()
        self.persist_settings()

    def _on_parallel_change(self, value: str) -> None:
        """Set how many playlist videos download at once."""
        try:
            self._parallel = max(1, int(str(value).strip()))
        except ValueError:
            self._parallel = 1
        self.persist_settings()

    def _pick_3gp_format(self):
        """Return the best source FormatChoice for 3GP (480p preferred)."""
        video = [f for f in self._available_formats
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
        if not self._available_formats:
            return
        video = [f for f in self._available_formats
                 if f.kind == "video_height" and f.height and f.height <= 480]
        if not video:
            video = [f for f in self._available_formats
                     if f.kind == "video_height" and f.height]
        target = self._pick_3gp_format()
        if not video or target is None:
            return
        labels = [f.display_label for f in video] + [AUDIO_QUALITY_LABEL]
        if target.display_label not in labels:
            target = video[0]
        self.quality_menu.configure(values=labels)
        self.quality_menu.set(target.display_label)
        self._on_quality_change(target.display_label)

    def _restore_quality_after_3gp(self) -> None:
        """Re-show all qualities and restore the pre-3GP selection."""
        previous = self._pre_3gp_label
        self._pre_3gp_label = None
        if not self._available_formats:
            return
        labels = [f.display_label for f in self._available_formats]
        self.quality_menu.configure(values=labels)
        label = previous if previous in labels else labels[0]
        self.quality_menu.set(label)
        self._on_quality_change(label)

    def _update_convert_controls_state(self) -> None:
        mode = self.output_menu.get()
        self.conversion_quality_menu.configure(
            state="normal" if "mp4" in exports.MODES[mode] else "disabled")
        self.delete_original_check.configure(
            state="normal" if mode not in (exports.ORIGINAL, exports.AUDIO) else "disabled")
        if not self._convert_3gp:
            labels = ([fmt.display_label for fmt in self._available_formats]
                      or ["Best available", AUDIO_QUALITY_LABEL])
            self.quality_menu.configure(values=labels)
            selection = self.quality_menu.get()
            if mode == exports.AUDIO:
                selection = AUDIO_QUALITY_LABEL
            elif selection not in labels or selection == AUDIO_QUALITY_LABEL:
                selection = labels[0]
            self.quality_menu.set(selection)
            self._on_quality_change(selection)
        self.quality_menu.configure(state="normal")

    def _output_settings(self, fmt):
        mode = self.output_menu.get()
        audio = mode == exports.AUDIO or (mode == exports.ORIGINAL and fmt and fmt.is_audio)
        formats = () if audio else exports.MODES[mode]
        height = fmt.height if fmt and not fmt.is_audio else None
        selector = fmt.as_selector() if fmt else "bestvideo+bestaudio/best"
        return formats, bool(audio), height, selector

    def _get_preset(self):
        """Return the :class:`QualityPreset` currently selected in the UI."""
        from ..converter import get_preset_by_label
        return get_preset_by_label(self.conversion_quality_menu.get())

    def _on_delete_original_toggle(self) -> None:
        """Toggle the delete-original flag when the checkbox is clicked."""
        self._delete_original = (self.delete_original_check.get() == 1)
        self.persist_settings()

    def _playlist_output_folder(self, folder: str) -> str:
        from ..utils import ensure_subfolder, sanitize_folder_name

        output = ensure_subfolder(folder, "playlist")
        if self._playlist_info is not None:
            output = ensure_subfolder(
                output, sanitize_folder_name(self._playlist_info.title))
        return output

    def _open_folder(self) -> None:
        from ..utils import open_folder

        try:
            target = self._last_output_folder or self._playlist_output_folder(
                self.folder_var.get().strip())
            open_folder(target)
        except (OSError, ValueError) as exc:
            self._show_error("Cannot open folder", str(exc))

    def _set_busy(self, busy: bool) -> None:
        if busy:
            self.download_btn.configure(state="disabled")
        else:
            self.download_btn.configure(
                state="normal" if self._selected_indices else "disabled")
        controls = (self.output_menu, self.parallel_menu)
        for control in controls:
            control.configure(state="disabled" if busy else "normal")
        if busy:
            for control in (self.quality_menu, self.conversion_quality_menu,
                            self.delete_original_check, self.folder_entry,
                            self.cookies_file_entry):
                control.configure(state="disabled")
        else:
            self.folder_entry.configure(state="normal")
            self.cookies_file_entry.configure(state="normal")
            self._update_convert_controls_state()
        self.cancel_btn.configure(
            state="normal" if busy else "disabled")
        self.fetch_btn.configure(
            state="disabled" if busy else "normal")
        if self._playlist_preview is not None:
            self._playlist_preview.set_selection_enabled(not busy)

    def _show_failed(self) -> None:
        """Print all failed items (title, URL, error) in the log."""
        if not self._failed_items:
            return
        dialog = ctk.CTkToplevel(self)
        dialog.title("Failed playlist items")
        dialog.geometry("650x380")
        dialog.transient(self.winfo_toplevel())
        details = ctk.CTkTextbox(dialog, wrap="word")
        details.pack(fill="both", expand=True, padx=16, pady=16)
        for item in self._failed_items:
            error = sanitize_log_text(item["error"])
            details.insert("end", f"{item['title']} · {item['type']}\n{error}\n{item['url']}\n\n")
        details.configure(state="disabled")

    def _retry_failed(self) -> None:
        """Re-download only the failed items using current settings."""
        if not self._failed_items:
            return
        folder = self.folder_var.get().strip()
        if not is_writable_folder(folder):
            self._show_error("Invalid folder",
                             "Please choose a valid, writable folder.")
            return
        self.persist_settings()

        # Build a list of entries from the failed items.
        from ..metadata import PlaylistEntry
        try:
            dest_folder = self._playlist_output_folder(folder)
        except (ValueError, OSError) as exc:
            self._show_error("Folder error", str(exc))
            return

        retry_entries = []
        for item in self._failed_items:
            retry_entries.append(PlaylistEntry(
                index=len(retry_entries) + 1,
                url=item["url"],
                title=item["title"],
                duration_seconds=0,
                thumbnail_url="",
            ))

        # Clear the old failed list — we'll track new failures during retry.
        old_count = len(self._failed_items)
        self._failed_items = []

        fmt = self._selected_format
        formats, is_audio, height, selector = self._output_settings(fmt)

        self._playlist_total = len(retry_entries)
        self._playlist_done = 0
        self._download_count = 0
        self._current_video_prefix = ""
        self.overall_progress.set(0)
        self.dl_progress.set(0)
        self.dl_percent_label.configure(text="0%")
        self.dl_speed_label.configure(text="0 B/s")
        self.dl_size_label.configure(text="-- / --")
        self.dl_eta_label.configure(text="--:--")
        self.dl_title_label.configure(text="Retrying failed...")
        self.cv_progress.set(0)
        self.cv_percent_label.configure(text="0%")
        self.cv_title_label.configure(text="Waiting...")
        self.counter_pill.set_status(
            "info", f"0 / {self._playlist_total}")
        self.overall_status_label.configure(
            text=f"Retrying {old_count} failed item(s)...")
        # Hide the buttons during retry.
        self.show_failed_btn.configure(state="disabled")
        self.retry_failed_btn.configure(state="disabled")
        self.log_view.append(
            f"Retrying {old_count} failed item(s) with current "
            f"settings...", "info")
        # Show which cookies file is being used (if any).
        cookies_file = self._get_cookies_file()
        if cookies_file:
            self.log_view.append(
                f"  Using cookies: {cookies_file}", "muted")
        self._run_exports = bool(formats)
        self._run_parallel = self._parallel
        self._set_busy(True)

        cookies_file = self._get_cookies_file()
        self._downloader = Downloader(
            event_callback=self._event_queue.put,
            cookies_file=cookies_file, output_formats=formats,
            source_label=exports.source_label(self.output_menu.get(), is_audio, height),
        )
        if not formats:
            # Conversion disabled — plain downloads, no post-processing.
            self._worker = threading.Thread(
                target=self._downloader.download_playlist_with_selection,
                args=(retry_entries, dest_folder,
                      selector if not is_audio else "bestaudio/best",
                      is_audio, self._parallel),
                daemon=True,
            )
        else:
            self._worker = threading.Thread(
                target=self._downloader.download_playlist_premiere_ready,
                args=(retry_entries, dest_folder, height, is_audio,
                      self._get_preset(), self._delete_original,
                      False, self._parallel),
                daemon=True,
            )
        self._last_output_folder = dest_folder
        self._worker.start()

    def _show_error(self, title: str, message: str) -> None:
        messagebox.showerror(title, message)

    # ------------------------------------------------------------------
    # Worker -> queue -> main thread event loop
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
        # Download info (what yt-dlp actually picked).
        if event_type == "download_info":
            target = event.get("target", "?")
            actual = event.get("actual", "?")
            codec = event.get("codec", "?")
            ext = event.get("ext", "?")
            self.log_view.append(
                f"    Selected: {actual} ({codec}, .{ext}) "
                f"[target: {target}]", "info")
            return
        # Download events.
        if event_type == DownloadEvents.PLAYLIST_INFO:
            # We already know the count from the selection; ignore.
            pass
        elif event_type == DownloadEvents.VIDEO_START:
            self._on_video_start(event)
        elif event_type == DownloadEvents.PROGRESS:
            self._on_progress(event)
        elif event_type == DownloadEvents.VIDEO_DONE:
            self._on_video_done(event)
        elif event_type == DownloadEvents.ALL_DOWNLOADED:
            self.log_view.append("All downloads complete, finishing conversions...", "info")
            self.dl_title_label.configure(text="All downloads processed.")
        elif event_type == DownloadEvents.CONVERSION_START:
            self._on_conversion_start(event)
        elif event_type == DownloadEvents.CONVERSION_PROGRESS:
            self._on_conversion_progress(event)
        elif event_type == DownloadEvents.CONVERSION_DONE:
            self._on_conversion_done(event)
        elif event_type == DownloadEvents.CONVERSION_SKIPPED:
            self._on_conversion_skipped(event)
        elif event_type == DownloadEvents.CONVERSION_FAILED:
            self._on_conversion_failed(event)
        elif event_type == DownloadEvents.VIDEO_SKIPPED:
            self._on_video_skipped(event)
        elif event_type == DownloadEvents.FINISHED:
            self._on_finished()
        elif event_type == DownloadEvents.CANCELLED:
            self._on_cancelled()
        elif event_type == DownloadEvents.ERROR:
            self._on_error(event)

    def _on_video_start(self, event: dict) -> None:
        index = event.get("index", 0)
        total = event.get("total", self._playlist_total)
        title = event.get("title", "Unknown title")
        self._current_video_prefix = f"[{index}/{total}] "
        display = truncate_text(title, max_length=70)
        if self._run_parallel > 1:
            self.dl_title_label.configure(
                text=f"Starting: {display}  (up to {self._run_parallel} in parallel)")
        else:
            self.dl_progress.set(0)
            self.dl_percent_label.configure(text="0%")
            self.dl_title_label.configure(
                text=f"Downloading: {display}")
        self.log_view.append(f"[{index}/{total}] Starting: {title}", "info")

    def _on_progress(self, event: dict) -> None:
        from ..utils import (format_speed, format_eta_clock, format_bytes,
                             SpeedSmoother)
        progress = event.get("progress") or 0
        self.dl_progress.set(progress)
        self.dl_percent_label.configure(text=f"{progress * 100:.0f}%")
        if event.get("parallel"):
            active = event.get("active", self._run_parallel)
            self.dl_title_label.configure(
                text=f"Downloading {active} files in parallel...")
        # Smoothed speed (3-second rolling average) so the readout
        # doesn't jump around with network jitter.
        smoother = getattr(self, "_speed_smoother", None)
        if smoother is None:
            smoother = self._speed_smoother = SpeedSmoother()
        smoother.update(event.get("speed") or 0)
        self.dl_speed_label.configure(text=format_speed(smoother.value()))
        downloaded = event.get("downloaded_bytes") or 0
        total = event.get("total_bytes") or 0
        self.dl_size_label.configure(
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
        self.dl_eta_label.configure(text=format_eta_clock(remaining_s))

    def _on_video_done(self, event: dict) -> None:
        # Download phase complete — increment download counter.
        self._download_count += 1
        if self._run_parallel > 1 and self._playlist_total > 0:
            done = min(self._download_count / self._playlist_total, 1.0)
            self.dl_progress.set(done)
            self.dl_percent_label.configure(text=f"{done * 100:.0f}%")
        else:
            self.dl_progress.set(1)
            self.dl_percent_label.configure(text="100%")
        self.dl_size_label.configure(text="-- / --")
        self.log_view.append(
            f"  Downloaded: {event.get('title', '')}", "success")
        # With conversion disabled there are no conversion events to
        # advance the overall bar; count the download as complete.
        if not self._run_exports:
            self._playlist_done += 1
            self._update_overall_progress()

    # ------------------------------------------------------------------
    # Conversion event handlers (playlist) — run in parallel with download
    # ------------------------------------------------------------------

    def _on_conversion_start(self, event: dict) -> None:
        title = event.get("title", "video")
        encoder = event.get("encoder", "CPU")
        target_label = encoder
        self.cv_progress.set(0)
        self.cv_percent_label.configure(text="0%")
        self.cv_encoder_label.configure(text=encoder)
        self.cv_info_label.configure(text="--:--")
        display = truncate_text(title, max_length=70)
        self.cv_title_label.configure(
            text=f"Converting to {target_label}: {display}")
        self.log_view.append(
            f"  Converting to {target_label}: {title}", "info")
        self.log_view.append(
            f"    Using encoder: {encoder}", "muted")

    def _on_conversion_progress(self, event: dict) -> None:
        progress = event.get("progress") or 0
        info = event.get("info", "")
        self.cv_progress.set(progress)
        self.cv_percent_label.configure(text=f"{progress * 100:.0f}%")
        self.cv_info_label.configure(text=info)

    def _on_conversion_done(self, event: dict) -> None:
        outputs = event.get("output_paths") or [event.get("output_path", "")]
        self.cv_progress.set(1)
        self.cv_percent_label.configure(text="100%")
        self._playlist_done += 1
        self._update_overall_progress()
        for output in outputs:
            self.log_view.append(f"    Exported: {output}", "success")
        self.cv_title_label.configure(text="Idle.")

    def _on_conversion_skipped(self, event: dict) -> None:
        reason = event.get("reason", "")
        self._playlist_done += 1
        self._update_overall_progress()
        self.log_view.append(
            f"    No conversion needed ({reason})", "muted")
        self.cv_title_label.configure(text="Idle.")

    def _on_conversion_failed(self, event: dict) -> None:
        title = event.get("title", "video")
        error = event.get("error", "")
        url = event.get("url", "")
        self._failed_items.append({
            "title": title, "url": url, "error": error,
            "type": "conversion",
        })
        self._playlist_done += 1
        self._update_overall_progress()
        self.log_view.append(
            f"    Conversion failed for {title}: {error}", "error")
        self.log_view.append(
            "    Original file kept — you can convert it manually.",
            "warning")
        self.cv_title_label.configure(text="Idle.")

    def _on_video_skipped(self, event: dict) -> None:
        title = event.get("title", "video")
        error = event.get("error", "")
        url = event.get("url", "")
        self._failed_items.append({
            "title": title, "url": url, "error": error,
            "type": "download",
        })
        self._playlist_done += 1
        self._update_overall_progress()
        self.log_view.append(
            f"  Skipped: {title} "
            f"({sanitize_log_text(error)})", "warning")

    def _on_finished(self) -> None:
        self.dl_progress.set(1)
        self.dl_percent_label.configure(text="100%")
        if self._playlist_done >= self._playlist_total:
            self.cv_progress.set(1)
            self.cv_percent_label.configure(text="100%")
            self.overall_progress.set(1)
        self.counter_pill.set_status(
            "warning" if self._failed_items else "success",
            f"{self._playlist_done - len(self._failed_items)} succeeded")
        if self._failed_items:
            self.overall_status_label.configure(
                text=f"Finished — {len(self._failed_items)} failed.")
            self.log_view.append(
                f"Playlist finished with {len(self._failed_items)} "
                f"failure(s).", "warning")
            self.show_failed_btn.configure(state="normal")
            self.retry_failed_btn.configure(state="normal")
        else:
            self.overall_status_label.configure(text="Playlist finished.")
            self.log_view.append("Playlist download finished.", "success")
            self.show_failed_btn.configure(state="disabled")
            self.retry_failed_btn.configure(state="disabled")
        self.dl_title_label.configure(text="Done.")
        self.cv_title_label.configure(text="Done.")
        self._set_busy(False)
        self._downloader = None
        self._worker = None

    def _on_cancelled(self) -> None:
        self.dl_title_label.configure(text="Cancelled.")
        self.cv_title_label.configure(text="Cancelled.")
        self.counter_pill.set_status("warning", "Cancelled")
        self.log_view.append(
            "Playlist download cancelled by the user.", "warning")
        self._set_busy(False)
        self._downloader = None
        self._worker = None

    def _on_error(self, event: dict) -> None:
        self.dl_title_label.configure(text="Error.")
        self.cv_title_label.configure(text="Error.")
        self.counter_pill.set_status("error", "Error")
        self.log_view.append(
            f"ERROR: {sanitize_log_text(event.get('error', ''))}", "error")
        self._set_busy(False)
        self._downloader = None
        self._worker = None

    def _update_overall_progress(self) -> None:
        if self._playlist_total > 0:
            ratio = self._playlist_done / self._playlist_total
            self.overall_progress.set(ratio)
            self.counter_pill.set_status(
                "downloading",
                f"{self._playlist_done} / {self._playlist_total} processed")
            self.overall_status_label.configure(
                text=f"{self._download_count} downloaded, "
                     f"{self._playlist_done - len(self._failed_items)} succeeded, "
                     f"{len(self._failed_items)} failed")
