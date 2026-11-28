"""
Card component
==============

A rounded, elevated surface that groups related content.

A card has an optional title row and a content area. The title row is
rendered as a small bold heading; the content area is whatever the
caller packs into it.

Usage
-----
::

    card = Card(parent, title="Download")
    card.pack(fill="both", expand=True)
    # Pack your widgets into ``card.content`` (not ``card`` itself).
    some_widget = CTkLabel(card.content, text="Hello")
    some_widget.pack(padx=10, pady=10)
"""

from __future__ import annotations

import customtkinter as ctk

from ..theme import (
    COLOR_BORDER,
    COLOR_SURFACE,
    COLOR_TEXT,
    COLOR_TEXT_MUTED,
    FONT_HEADING,
    FONT_SMALL,
    PAD_CARD,
    RADIUS_CARD,
)


class Card(ctk.CTkFrame):
    """A rounded surface with an optional title and a content frame.

    Pack/grid children into :attr:`content`, not into the card itself.
    """

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        title: str | None = None,
        subtitle: str | None = None,
        **kwargs,
    ) -> None:
        # Strip styling kwargs that we want to enforce from the theme.
        kwargs.setdefault("fg_color", COLOR_SURFACE)
        kwargs.setdefault("corner_radius", RADIUS_CARD)
        kwargs.setdefault("border_width", 1)
        kwargs.setdefault("border_color", COLOR_BORDER)
        super().__init__(master, **kwargs)

        # The card uses a single internal column so children fill width.
        self.columnconfigure(0, weight=1)

        next_row = 0
        if title:
            self._title_label = ctk.CTkLabel(
                self,
                text=title,
                font=FONT_HEADING,
                text_color=COLOR_TEXT,
                anchor="w",
            )
            self._title_label.grid(
                row=next_row, column=0, sticky="ew",
                padx=PAD_CARD, pady=(PAD_CARD, 0),
            )
            next_row += 1

            if subtitle:
                self._subtitle_label = ctk.CTkLabel(
                    self,
                    text=subtitle,
                    font=FONT_SMALL,
                    text_color=COLOR_TEXT_MUTED,
                    anchor="w",
                )
                self._subtitle_label.grid(
                    row=next_row, column=0, sticky="ew",
                    padx=PAD_CARD, pady=(2, 0),
                )
                next_row += 1

        # Content frame - callers pack/grid their widgets here.
        self.content = ctk.CTkFrame(self, fg_color="transparent")
        # Bottom padding is applied here so it only shows when there's
        # actual content.
        self.content.grid(
            row=next_row, column=0, sticky="nsew",
            padx=PAD_CARD,
            pady=(PAD_CARD if not title else 12, PAD_CARD),
        )
        self.content.columnconfigure(0, weight=1)
        # Let the content area expand when the card grows.
        self.rowconfigure(next_row, weight=1)
