"""
StatusPill component
====================

A small, fully-rounded label used to display status information
(e.g. "Ready", "Downloading", "Error") with a color-coded background.

The pill is read-only - call :meth:`set_status` to change its text and
color theme in one shot.
"""

from __future__ import annotations

import customtkinter as ctk

from ..theme import (
    COLOR_SUCCESS,
    COLOR_ERROR,
    COLOR_INFO,
    COLOR_WARNING,
    COLOR_TEXT,
    COLOR_SURFACE_HOVER,
    FONT_SMALL,
    RADIUS_PILL,
)


# Map of semantic status -> (background, text color). Text is always
# dark on bright backgrounds for contrast.
STATUS_THEMES = {
    "ready":     (COLOR_SURFACE_HOVER, COLOR_TEXT),
    "info":      (COLOR_INFO,           "#0f1117"),
    "downloading": (COLOR_INFO,         "#0f1117"),
    "success":   (COLOR_SUCCESS,        "#0f1117"),
    "warning":   (COLOR_WARNING,        "#0f1117"),
    "error":     (COLOR_ERROR,          "#0f1117"),
}


class StatusPill(ctk.CTkLabel):
    """A pill-shaped status badge.

    Parameters
    ----------
    master:
        Parent widget.
    text:
        Initial label text.
    status:
        One of ``ready``, ``info``, ``downloading``, ``success``,
        ``warning``, ``error``. Defaults to ``ready``.
    """

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        text: str = "Ready",
        status: str = "ready",
    ) -> None:
        bg, fg = STATUS_THEMES.get(status, STATUS_THEMES["ready"])
        super().__init__(
            master,
            text=text,
            font=FONT_SMALL,
            text_color=fg,
            fg_color=bg,
            corner_radius=RADIUS_PILL,
            height=24,
            padx=12,
            anchor="center",
        )

    def set_status(self, status: str, text: str | None = None) -> None:
        """Update the pill's color and (optionally) its text."""
        bg, fg = STATUS_THEMES.get(status, STATUS_THEMES["ready"])
        self.configure(fg_color=bg, text_color=fg)
        if text is not None:
            self.configure(text=text)
