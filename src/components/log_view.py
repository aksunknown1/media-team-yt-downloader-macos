"""
LogView component
=================

A read-only, monospace, dark-themed text area with an integrated
scrollbar. Used by both downloader tabs to show progress messages.

Thread safety
-------------
The :meth:`append` method may be called from any thread. Internally it
schedules the actual widget update on the Tk main loop via ``after(0)``,
so we never touch the Text widget from a worker thread.
"""

from __future__ import annotations

import customtkinter as ctk

from ..theme import (
    COLOR_BG,
    COLOR_BORDER,
    COLOR_ERROR,
    COLOR_SUCCESS,
    COLOR_TEXT,
    COLOR_TEXT_MUTED,
    COLOR_WARNING,
    FONT_MONO,
    RADIUS_INPUT,
)


class LogView(ctk.CTkFrame):
    """A themed, scrollable, append-only log widget."""

    def __init__(self, master: ctk.CTkBaseClass, height: int = 200,
                 max_lines: int = 1000) -> None:
        super().__init__(
            master,
            fg_color=COLOR_BG,
            corner_radius=RADIUS_INPUT,
            border_width=1,
            border_color=COLOR_BORDER,
        )
        self._max_lines = max(100, max_lines)

        self.columnconfigure(0, weight=1)
        self.rowconfigure(0, weight=1)

        # CTkTextbox gives us a themed scrollbar out of the box.
        self._textbox = ctk.CTkTextbox(
            self,
            font=FONT_MONO,
            text_color=COLOR_TEXT,
            fg_color=COLOR_BG,
            wrap="word",
            activate_scrollbars=True,
            height=height,
        )
        self._textbox.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        self._textbox.configure(state="disabled")

        # Tag colors for log levels.
        self._textbox.tag_config("info", foreground=COLOR_TEXT)
        self._textbox.tag_config("muted", foreground=COLOR_TEXT_MUTED)
        self._textbox.tag_config("success", foreground=COLOR_SUCCESS)
        self._textbox.tag_config("warning", foreground=COLOR_WARNING)
        self._textbox.tag_config("error", foreground=COLOR_ERROR)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def append(self, message: str, level: str = "info") -> None:
        """Append a line to the log. Safe to call from any thread.

        Parameters
        ----------
        message:
            The text to append. A newline is added automatically.
        level:
            One of ``info``, ``muted``, ``success``, ``warning``,
            ``error``. Defaults to ``info``.
        """
        # Schedule on the main thread - Text widgets are not thread-safe.
        self.after(0, self._append_impl, message, level)

    def clear(self) -> None:
        """Erase all log content. Safe to call from any thread."""
        self.after(0, self._clear_impl)

    # ------------------------------------------------------------------
    # Internal implementations (run on the main thread)
    # ------------------------------------------------------------------

    def _append_impl(self, message: str, level: str) -> None:
        # Only auto-scroll if the user is already near the bottom, so
        # reading an older error isn't interrupted by new log lines.
        try:
            at_bottom = self._textbox.yview()[1] >= 0.98
        except Exception:  # noqa: BLE001
            at_bottom = True
        self._textbox.configure(state="normal")
        self._textbox.insert("end", str(message) + "\n", level)
        # Keep memory bounded on long playlist jobs.
        try:
            line_count = int(
                self._textbox.index("end-1c").split(".", 1)[0])
            if line_count > self._max_lines:
                self._textbox.delete(
                    "1.0", f"{line_count - self._max_lines + 1}.0")
        except Exception:  # noqa: BLE001
            pass
        if at_bottom:
            self._textbox.see("end")
        self._textbox.configure(state="disabled")

    def _clear_impl(self) -> None:
        self._textbox.configure(state="normal")
        self._textbox.delete("1.0", "end")
        self._textbox.configure(state="disabled")
