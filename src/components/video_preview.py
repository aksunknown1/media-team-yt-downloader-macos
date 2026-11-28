"""
VideoPreview component
======================

A card that displays metadata for a fetched video:

::

    +----------------------------------------------------+
    |  [thumbnail]   Title of the video                  |
    |                Uploader - 3m 45s                   |
    |                                                    |
    |                Quality: [1080p v]   [color chip]   |
    +----------------------------------------------------+

The caller passes in a :class:`~src.metadata.VideoInfo` and a
:class:`~src.thumbnail.ThumbnailLoader`. The preview requests the
thumbnail asynchronously and falls back to a placeholder.
"""

from __future__ import annotations

from typing import Optional

import customtkinter as ctk

from ..metadata import VideoInfo
from ..thumbnail import ThumbnailLoader, make_placeholder
from ..theme import (
    COLOR_BORDER,
    COLOR_SURFACE_HOVER,
    COLOR_TEXT,
    COLOR_TEXT_MUTED,
    FONT_BODY,
    FONT_BODY_BOLD,
    FONT_HEADING,
    FONT_SMALL,
    GAP_ELEMENT,
    HEIGHT_INPUT,
    QUALITY_COLORS,
    RADIUS_INPUT,
)


# Thumbnail size used by the preview (16:9). Kept compact so the
# preview card doesn't push the Progress and Log cards off-screen.
THUMB_SIZE = (160, 90)


class VideoPreview(ctk.CTkFrame):
    """Card showing a fetched video's metadata + quality selector."""

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        video_info: VideoInfo,
        thumbnail_loader: ThumbnailLoader,
        on_quality_change: Optional[callable] = None,
    ) -> None:
        super().__init__(master, fg_color="transparent")
        self._on_quality_change = on_quality_change
        self._thumbnail_loader = thumbnail_loader
        self._video_info = video_info
        # Track the currently-selected FormatChoice. Defaults to "best".
        self._selected_format = video_info.formats[0] if video_info.formats else None

        self._build_ui()
        self._request_thumbnail()

    # ------------------------------------------------------------------
    # Public properties
    # ------------------------------------------------------------------

    @property
    def selected_format(self):
        """The :class:`FormatChoice` currently picked by the user."""
        return self._selected_format

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self) -> None:
        self.columnconfigure(1, weight=1)

        # --- Thumbnail on the left ------------------------------------
        self._placeholder = make_placeholder(THUMB_SIZE)
        self._thumb_label = ctk.CTkLabel(
            self, image=self._placeholder, text="",
            width=THUMB_SIZE[0], height=THUMB_SIZE[1],
            corner_radius=8, fg_color=COLOR_SURFACE_HOVER,
        )
        self._thumb_label.grid(row=0, column=0, sticky="nw",
                               padx=(0, GAP_ELEMENT * 2))

        # --- Right column: title, meta, quality selector --------------
        right = ctk.CTkFrame(self, fg_color="transparent")
        right.grid(row=0, column=1, sticky="nsew")
        right.columnconfigure(0, weight=1)

        # Title
        ctk.CTkLabel(
            right, text=self._video_info.title,
            font=FONT_HEADING, text_color=COLOR_TEXT,
            anchor="w", wraplength=380, justify="left",
        ).grid(row=0, column=0, sticky="ew", pady=(0, 4))

        # Uploader + duration
        meta_text = self._video_info.uploader
        if meta_text:
            meta_text += " - "
        meta_text += self._video_info.duration_label
        ctk.CTkLabel(
            right, text=meta_text,
            font=FONT_SMALL, text_color=COLOR_TEXT_MUTED,
            anchor="w",
        ).grid(row=1, column=0, sticky="w", pady=(0, GAP_ELEMENT))

        # Quality selector row
        quality_row = ctk.CTkFrame(right, fg_color="transparent")
        quality_row.grid(row=2, column=0, sticky="w")
        ctk.CTkLabel(
            quality_row, text="Quality", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED,
        ).grid(row=0, column=0, sticky="w", pady=(0, 4))

        selector_row = ctk.CTkFrame(right, fg_color="transparent")
        selector_row.grid(row=1, column=0, sticky="w")

        format_labels = [f.display_label for f in self._video_info.formats]
        # The internal label (without size) is used for matching.
        self._format_labels_internal = [f.label for f in self._video_info.formats]
        self._quality_menu = ctk.CTkOptionMenu(
            selector_row,
            values=format_labels if format_labels else ["Best available"],
            height=HEIGHT_INPUT, corner_radius=RADIUS_INPUT,
            fg_color=COLOR_SURFACE_HOVER, button_color=COLOR_BORDER,
            button_hover_color=QUALITY_COLORS["best"],
            text_color=COLOR_TEXT, font=FONT_BODY,
            dropdown_fg_color=COLOR_SURFACE_HOVER,
            command=self._select_quality,
        )
        # Default to the first format ("Best available").
        if format_labels:
            self._quality_menu.set(format_labels[0])
        else:
            self._quality_menu.set("Best available")
        self._quality_menu.grid(row=0, column=0, sticky="w", padx=(0, 12))

        # Quality color chip - reflects the current selection.
        first_fmt = (self._video_info.formats[0]
                     if self._video_info.formats else None)
        chip_color = (self._color_for_format(first_fmt)
                      if first_fmt else QUALITY_COLORS["best"])
        self._quality_chip = ctk.CTkLabel(
            selector_row, text="",
            fg_color=chip_color, corner_radius=999,
            height=14, width=14,
        )
        self._quality_chip.grid(row=0, column=1, sticky="w", padx=(0, 6))
        self._quality_hint = ctk.CTkLabel(
            selector_row,
            text=(first_fmt.label.lower() if first_fmt else "best"),
            font=FONT_SMALL, text_color=COLOR_TEXT_MUTED,
        )
        self._quality_hint.grid(row=0, column=2, sticky="w")

    # ------------------------------------------------------------------
    # Thumbnail loading
    # ------------------------------------------------------------------

    def _request_thumbnail(self) -> None:
        url = self._video_info.thumbnail_url
        if not url:
            return
        self._thumbnail_loader.load(url, self._on_thumbnail_loaded)

    def _on_thumbnail_loaded(self, url: str, image: Optional[ctk.CTkImage]) -> None:
        # The widget may have been destroyed if the user re-fetched.
        if image is None or not self.winfo_exists():
            return
        self._thumb_label.configure(image=image)
        # Keep a reference so the image isn't garbage collected.
        self._loaded_image = image

    # ------------------------------------------------------------------
    # Quality change handling
    # ------------------------------------------------------------------

    def _handle_quality_change(self, choice: str) -> None:
        # The dropdown shows display_label (with size), but we match by
        # the internal label (without size).
        for fmt in self._video_info.formats:
            if fmt.display_label == choice or fmt.label == choice:
                self._selected_format = fmt
                # Update chip color based on the format's tier.
                self._quality_chip.configure(
                    fg_color=self._color_for_format(fmt))
                self._quality_hint.configure(text=fmt.label.lower())
                break
    def _select_quality(self, choice: str) -> None:
        self._handle_quality_change(choice)
        if self._on_quality_change is not None:
            self._on_quality_change(self._selected_format)

    @staticmethod
    def _color_for_format(fmt) -> str:
        """Pick a chip color from QUALITY_COLORS for a FormatChoice."""
        from ..theme import QUALITY_COLORS, COLOR_ACCENT
        if fmt.kind == "best":
            return QUALITY_COLORS["best"]
        if fmt.kind == "audio":
            return QUALITY_COLORS["audio"]
        if fmt.kind == "video_height":
            if fmt.height and fmt.height >= 1440:
                return QUALITY_COLORS["best"]   # purple for 4K/1440p
            if fmt.height and fmt.height >= 1080:
                return QUALITY_COLORS["1080p"]  # cyan for HD
            return QUALITY_COLORS["720p"]        # green for SD
        return COLOR_ACCENT
