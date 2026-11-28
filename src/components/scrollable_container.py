"""
ScrollableContainer component
=============================

A reliable scrolling container built on the classic Tkinter
Canvas + Frame + Scrollbar pattern.

Why not CTkScrollableFrame?
---------------------------
CTkScrollableFrame expands to fit its content rather than constraining
to the visible viewport. This means when the parent window is smaller
than the content, cards push off-screen with no scrollbar appearing.

This component solves that by using a Tkinter Canvas as the viewport,
an inner CTkFrame to hold the cards, and a CTkScrollbar wired to the
canvas's ``yview``. The canvas constrains itself to its grid cell
(the visible area), and the inner frame can be any height - the
scrollbar lets the user reach all of it.

Mouse wheel scrolling is supported on all platforms.

Usage
-----
::

    container = ScrollableContainer(parent)
    container.grid(row=0, column=0, sticky="nsew")
    # Pack/grid your widgets into ``container.content`` (not the
    # container itself).
    card = Card(container.content, title="Hello")
    card.pack(fill="x", pady=8)
"""

from __future__ import annotations

import customtkinter as ctk
import tkinter as tk

from ..theme import (
    COLOR_BG,
    COLOR_BORDER,
    COLOR_SURFACE_HOVER,
)


class ScrollableContainer(ctk.CTkFrame):
    """A scrolling container that constrains to its grid cell.

    Pack/grid children into :attr:`content`, not into the container
    itself.
    """

    def __init__(self, master: ctk.CTkBaseClass, **kwargs) -> None:
        kwargs.setdefault("fg_color", "transparent")
        super().__init__(master, **kwargs)

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        # Canvas acts as the viewport. It constrains to its grid cell
        # (the visible area) and scrolls the inner frame.
        self._canvas = tk.Canvas(
            self,
            bg=self._canvas_bg_color(),
            highlightthickness=0,
            bd=0,
        )
        self._canvas.grid(row=0, column=0, sticky="nsew")

        # Scrollbar on the right.
        self._scrollbar = ctk.CTkScrollbar(
            self,
            command=self._canvas.yview,
            button_color=COLOR_SURFACE_HOVER,
            button_hover_color=COLOR_BORDER,
        )
        self._scrollbar.grid(row=0, column=1, sticky="ns")
        self._canvas.configure(yscrollcommand=self._scrollbar.set)

        # Inner frame that holds the actual content. This can be any
        # height - the scrollbar lets the user reach all of it.
        self.content = ctk.CTkFrame(self._canvas, fg_color="transparent")
        self._inner_window = self._canvas.create_window(
            (0, 0), window=self.content, anchor="nw",
        )

        # Update the scroll region when the inner frame changes size.
        self.content.bind("<Configure>", self._on_content_configure)
        # Match the inner frame's width to the canvas width so cards
        # fill the available horizontal space.
        self._canvas.bind("<Configure>", self._on_canvas_configure)
        # Mouse wheel scrolling.
        self._canvas.bind("<Enter>", self._bind_mousewheel)
        self._canvas.bind("<Leave>", self._unbind_mousewheel)

    # ------------------------------------------------------------------
    # Color helper
    # ------------------------------------------------------------------

    def _canvas_bg_color(self) -> str:
        """Pick a background color for the canvas that matches the app."""
        # The canvas is a raw Tk widget, so it needs a hex color (not
        # a CTk color name). We use the app's background color.
        try:
            return COLOR_BG
        except Exception:  # noqa: BLE001
            return "#0f1117"

    # ------------------------------------------------------------------
    # Event handlers
    # ------------------------------------------------------------------

    def _on_content_configure(self, _event) -> None:
        """Update the canvas scroll region to encompass the content."""
        self._canvas.configure(scrollregion=self._canvas.bbox("all"))

    def _on_canvas_configure(self, event) -> None:
        """When the canvas resizes, match the content's width to it."""
        self._canvas.itemconfig(self._inner_window, width=event.width)

    def _bind_mousewheel(self, _event) -> None:
        """Bind mouse wheel scrolling when the mouse enters the canvas."""
        self._canvas.bind_all("<MouseWheel>", self._on_mousewheel)
        # Linux uses Button-4/5 for scroll up/down.
        self._canvas.bind_all("<Button-4>", self._on_mousewheel_linux)
        self._canvas.bind_all("<Button-5>", self._on_mousewheel_linux)

    def _unbind_mousewheel(self, _event) -> None:
        """Unbind mouse wheel when the mouse leaves the canvas."""
        self._canvas.unbind_all("<MouseWheel>")
        self._canvas.unbind_all("<Button-4>")
        self._canvas.unbind_all("<Button-5>")

    def _on_mousewheel(self, event) -> None:
        """Scroll with the mouse wheel (Windows / macOS)."""
        self._canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")

    def _on_mousewheel_linux(self, event) -> None:
        """Scroll with the mouse wheel (Linux)."""
        if event.num == 4:
            self._canvas.yview_scroll(-1, "units")
        elif event.num == 5:
            self._canvas.yview_scroll(1, "units")

    # ------------------------------------------------------------------
    # Programmatic scroll control (used in tests)
    # ------------------------------------------------------------------

    def scroll_to_top(self) -> None:
        """Scroll the content to the top."""
        self._canvas.yview_moveto(0.0)

    def scroll_to_bottom(self) -> None:
        """Scroll the content to the bottom."""
        self._canvas.yview_moveto(1.0)

    def can_scroll_down(self) -> bool:
        """Return True if there is content below the visible area."""
        yview = self._canvas.yview()
        return yview[1] < 1.0

    def can_scroll_up(self) -> bool:
        """Return True if there is content above the visible area."""
        yview = self._canvas.yview()
        return yview[0] > 0.0
