"""
PlaylistPreview component
=========================

A scrollable list of videos in a playlist, each with:

- A checkbox to include/exclude it from the download.
- A thumbnail (loaded async).
- The 1-based index, title, and duration.

Above the list are bulk-selection controls, including a custom index range.
"""

from __future__ import annotations

from tkinter import StringVar
from typing import Callable, Optional

import customtkinter as ctk

from ..utils import format_eta_clock
from ..metadata import PlaylistEntry, PlaylistInfo
from ..thumbnail import ThumbnailLoader, make_placeholder
from ..theme import (
    COLOR_ACCENT,
    COLOR_BORDER,
    COLOR_SURFACE_HOVER,
    COLOR_TEXT,
    COLOR_TEXT_MUTED,
    FONT_BODY,
    FONT_BODY_BOLD,
    FONT_SMALL,
    GAP_ELEMENT,
    RADIUS_INPUT,
)

ROW_THUMB_SIZE = (96, 54)


class PlaylistPreview(ctk.CTkFrame):
    """A scrollable, selectable list of playlist entries."""

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        playlist_info: PlaylistInfo,
        thumbnail_loader: ThumbnailLoader,
        on_selection_change: Optional[Callable[[set[int]], None]] = None,
    ) -> None:
        super().__init__(master, fg_color="transparent")
        self._playlist_info = playlist_info
        self._thumbnail_loader = thumbnail_loader
        self._on_selection_change = on_selection_change

        self._selected: set[int] = {e.index for e in playlist_info.entries}
        self._rows: dict[int, _PlaylistRow] = {}
        self._entries = list(playlist_info.entries)
        self._total = len(self._entries)
        self._visible_entries = self._entries
        self._scroll_check = None
        self._filter_after = None

        self._build_ui()

    @property
    def selected_indices(self) -> set[int]:
        return set(self._selected)

    @property
    def selected_count(self) -> int:
        return len(self._selected)

    def set_selection_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        state = "normal" if enabled else "disabled"
        self._select_all_button.configure(state=state)
        self._select_none_button.configure(state=state)
        self._range_start_entry.configure(state=state)
        self._range_end_entry.configure(state=state)
        self._select_range_button.configure(state=state)
        self._search_entry.configure(state=state)
        for row in self._rows.values():
            row.set_enabled(enabled)

    def _build_ui(self) -> None:
        self.columnconfigure(0, weight=1)
        self.rowconfigure(1, weight=1)

        # --- Toolbar ------------------------------------------------
        toolbar = ctk.CTkFrame(self, fg_color="transparent")
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, GAP_ELEMENT))
        toolbar.columnconfigure(6, weight=1)
        self._search = StringVar(master=self)
        self._search.trace_add("write", self._schedule_filter)
        ctk.CTkLabel(toolbar, text="Find a video", font=FONT_SMALL).grid(
            row=0, column=0, sticky="w", padx=(0, 8), pady=(0, 8))
        self._search_entry = ctk.CTkEntry(toolbar, textvariable=self._search, height=32)
        self._search_entry.grid(row=0, column=1, columnspan=6, sticky="ew", pady=(0, 8))

        self._select_all_button = ctk.CTkButton(
            toolbar, text="Select all", width=90, height=28,
            corner_radius=6, fg_color=COLOR_SURFACE_HOVER,
            hover_color=COLOR_BORDER, text_color=COLOR_TEXT,
            font=FONT_SMALL, command=self._select_all,
        )
        self._select_all_button.grid(row=1, column=0, padx=(0, 6))

        self._select_none_button = ctk.CTkButton(
            toolbar, text="Select none", width=90, height=28,
            corner_radius=6, fg_color=COLOR_SURFACE_HOVER,
            hover_color=COLOR_BORDER, text_color=COLOR_TEXT,
            font=FONT_SMALL, command=self._select_none,
        )
        self._select_none_button.grid(row=1, column=1, padx=(0, 12))

        ctk.CTkLabel(
            toolbar, text="Range", font=FONT_SMALL,
            text_color=COLOR_TEXT_MUTED,
        ).grid(row=1, column=2, padx=(0, 4))
        self._range_start_entry = ctk.CTkEntry(
            toolbar, width=48, height=28, placeholder_text="From",
            font=FONT_SMALL,
        )
        self._range_start_entry.grid(row=1, column=3, padx=(0, 4))
        self._range_end_entry = ctk.CTkEntry(
            toolbar, width=48, height=28, placeholder_text="To",
            font=FONT_SMALL,
        )
        self._range_end_entry.grid(row=1, column=4, padx=(0, 6))
        self._select_range_button = ctk.CTkButton(
            toolbar, text="Select range", width=96, height=28,
            corner_radius=6, fg_color=COLOR_SURFACE_HOVER,
            hover_color=COLOR_BORDER, text_color=COLOR_TEXT,
            font=FONT_SMALL, command=self._select_range,
        )
        self._select_range_button.grid(row=1, column=5, padx=(0, 12))

        self._counter_label = ctk.CTkLabel(
            toolbar, text="", font=FONT_BODY_BOLD, text_color=COLOR_TEXT,
        )
        self._counter_label.grid(row=2, column=0, columnspan=7, sticky="w", pady=(4, 0))

        # --- Scrollable list ----------------------------------------
        list_height = min(400, max(200, self._total * 56))
        list_wrapper = ctk.CTkFrame(self, fg_color="transparent", height=list_height)
        list_wrapper.grid(row=1, column=0, sticky="nsew", pady=(0, GAP_ELEMENT))
        list_wrapper.columnconfigure(0, weight=1)
        list_wrapper.rowconfigure(0, weight=1)
        list_wrapper.grid_propagate(False)

        self._scroll = ctk.CTkScrollableFrame(
            list_wrapper, fg_color="transparent",
            corner_radius=RADIUS_INPUT,
            scrollbar_button_color=COLOR_SURFACE_HOVER,
            scrollbar_button_hover_color=COLOR_BORDER,
        )
        self._scroll.grid(row=0, column=0, sticky="nsew")
        self._scroll.columnconfigure(0, weight=1)

        self._pending_entries = list(self._entries)
        self._batch_size = 24
        self._initial_batch = 24
        self._enabled = True

        self.after(50, lambda: self._bind_wheel_recursive(self._scroll))
        # Build only the first screenful; more rows load as the user
        # scrolls. A 10,000-entry playlist must not create 10,000 Tk
        # widgets (and 10,000 thumbnail requests) up front.
        self._build_next_batch(self._initial_batch)
        self._update_counter()
        self._fire_change()
        self._schedule_scroll_check()

    def _schedule_filter(self, *_args) -> None:
        if self._filter_after is not None:
            self.after_cancel(self._filter_after)
        self._filter_after = self.after(160, self._filter_rows)

    def _filter_rows(self) -> None:
        self._filter_after = None
        if self._scroll_check is not None:
            self.after_cancel(self._scroll_check)
            self._scroll_check = None
        query = self._search.get().casefold().strip()
        self._visible_entries = [e for e in self._entries if query in e.title.casefold()]
        for row in self._rows.values():
            row.destroy()
        self._rows.clear()
        self._pending_entries = list(self._visible_entries)
        self._scroll._parent_canvas.yview_moveto(0)
        self._select_all_button.configure(text="Select matches" if query else "Select all")
        self._select_none_button.configure(text="Clear matches" if query else "Select none")
        self._build_next_batch(self._initial_batch)
        self._update_counter()
        self._schedule_scroll_check()

    def _schedule_scroll_check(self) -> None:
        if self._pending_entries:
            self._scroll_check = self.after(200, self._check_scroll)

    def destroy(self) -> None:
        for callback in (self._filter_after, self._scroll_check):
            if callback is not None:
                self.after_cancel(callback)
        super().destroy()

    def _bind_wheel_recursive(self, widget) -> None:
        widget.bind("<MouseWheel>", self._on_mouse_wheel, add="+")
        widget.bind("<Button-4>", self._on_mouse_wheel, add="+")
        widget.bind("<Button-5>", self._on_mouse_wheel, add="+")
        for child in widget.winfo_children():
            self._bind_wheel_recursive(child)

    def _check_scroll(self) -> None:
        """Load the next row batch when the user nears the bottom."""
        self._scroll_check = None
        if not self._pending_entries:
            return
        try:
            first, last = self._scroll._parent_canvas.yview()
            viewport_full = (last - first) >= 0.999
        except Exception:  # noqa: BLE001
            last = 1.0
            viewport_full = False
        if last >= 0.9 or viewport_full:
            self._build_next_batch(self._batch_size)
        self._schedule_scroll_check()

    def _build_next_batch(self, count: int) -> None:
        batch = self._pending_entries[:count]
        self._pending_entries = self._pending_entries[count:]
        for entry in batch:
            row = _PlaylistRow(
                self._scroll,
                entry=entry,
                thumbnail_loader=self._thumbnail_loader,
                initially_selected=(entry.index in self._selected),
                on_toggle=self._handle_row_toggle,
            )
            row.set_enabled(self._enabled)
            row.pack(fill="x", pady=(0, 2))
            self._bind_wheel_recursive(row)
            self._rows[entry.index] = row

    def _on_mouse_wheel(self, event) -> str:
        if getattr(event, "delta", 0):
            units = -int(event.delta / 120)
        elif getattr(event, "num", None) == 4:
            units = -1
        else:
            units = 1
        try:
            self._scroll._parent_canvas.yview_scroll(units * 3, "units")
        except Exception:
            pass
        return "break"

    def _select_all(self) -> None:
        for entry in self._visible_entries:
            self._selected.add(entry.index)
        for row in self._rows.values():
            row.set_selected(True)
        self._update_counter()
        self._fire_change()

    def _select_none(self) -> None:
        self._selected.difference_update(entry.index for entry in self._visible_entries)
        for row in self._rows.values():
            row.set_selected(False)
        self._update_counter()
        self._fire_change()

    def _select_range(self) -> None:
        try:
            start = int(self._range_start_entry.get().strip())
            end = int(self._range_end_entry.get().strip())
        except ValueError:
            self._counter_label.configure(text="Enter numeric range")
            return

        max_index = max((entry.index for entry in self._entries), default=0)
        if start < 1 or end < start or end > max_index:
            self._counter_label.configure(text=f"Range must be 1–{max_index}")
            return

        selected = {entry.index for entry in self._entries if start <= entry.index <= end}
        self._selected = selected
        for index, row in self._rows.items():
            row.set_selected(index in selected)
        self._update_counter()
        self._fire_change()

    def _handle_row_toggle(self, index: int, is_selected: bool) -> None:
        if is_selected:
            self._selected.add(index)
        else:
            self._selected.discard(index)
        self._update_counter()
        self._fire_change()

    def _update_counter(self) -> None:
        sel = len(self._selected)
        seconds = sum(e.duration_seconds or 0 for e in self._entries if e.index in self._selected)
        details = f" · {len(self._visible_entries)} matches" if self._search.get().strip() else ""
        self._counter_label.configure(
            text=f"{sel} of {self._total} selected · {format_eta_clock(seconds)}{details}")

    def _fire_change(self) -> None:
        if self._on_selection_change is not None:
            self._on_selection_change(set(self._selected))


class _PlaylistRow(ctk.CTkFrame):
    """One row in the playlist preview list."""

    def __init__(
        self,
        master: ctk.CTkBaseClass,
        entry: PlaylistEntry,
        thumbnail_loader: ThumbnailLoader,
        initially_selected: bool,
        on_toggle: Callable[[int, bool], None],
    ) -> None:
        super().__init__(
            master,
            fg_color=COLOR_SURFACE_HOVER,
            corner_radius=8,
        )
        self._entry = entry
        self._on_toggle = on_toggle
        self._is_selected = initially_selected
        self._thumbnail_loader = thumbnail_loader
        self._loaded_image = None

        self.columnconfigure(2, weight=1)
        self._build_ui()
        self._request_thumbnail()

    def set_selected(self, selected: bool) -> None:
        self._is_selected = selected
        if selected:
            self._checkbox.select()
        else:
            self._checkbox.deselect()
        self.configure(
            fg_color=COLOR_SURFACE_HOVER if selected else "transparent")

    def set_enabled(self, enabled: bool) -> None:
        self._checkbox.configure(state="normal" if enabled else "disabled")

    def _build_ui(self) -> None:
        self._checkbox = ctk.CTkCheckBox(
            self, text="",
            command=self._handle_toggle,
            width=20, height=20, corner_radius=4,
            fg_color=COLOR_ACCENT, hover_color=COLOR_ACCENT,
            border_color=COLOR_BORDER,
        )
        if self._is_selected:
            self._checkbox.select()
        else:
            self._checkbox.deselect()
        self._checkbox.grid(row=0, column=0, sticky="w",
                            padx=(6, 6), pady=6)

        self._placeholder = make_placeholder(ROW_THUMB_SIZE)
        self._thumb_label = ctk.CTkLabel(
            self, image=self._placeholder, text="",
            width=ROW_THUMB_SIZE[0], height=ROW_THUMB_SIZE[1],
            corner_radius=4, fg_color="transparent",
        )
        self._thumb_label.grid(row=0, column=1, sticky="w", padx=(0, 8))

        text_frame = ctk.CTkFrame(self, fg_color="transparent")
        text_frame.grid(row=0, column=2, sticky="ew", pady=6)
        text_frame.columnconfigure(0, weight=1)

        info_row = ctk.CTkFrame(text_frame, fg_color="transparent")
        info_row.grid(row=0, column=0, sticky="ew")
        info_row.columnconfigure(0, weight=1)

        self._title_label = ctk.CTkLabel(
            info_row,
            text=f"{self._entry.index}. {self._entry.title}",
            font=FONT_BODY_BOLD, text_color=COLOR_TEXT,
            anchor="w", justify="left", wraplength=480,
        )
        self._title_label.grid(row=0, column=0, sticky="ew")
        info_row.bind("<Configure>", lambda event: self._title_label.configure(
            wraplength=max(100, event.width - 68)))

        self._duration_label = ctk.CTkLabel(
            info_row,
            text=self._entry.duration_label,
            font=FONT_SMALL, text_color=COLOR_TEXT_MUTED,
            anchor="e",
        )
        self._duration_label.grid(row=0, column=1, sticky="e", padx=(8, 0))

        clickable_widgets = [self, self._thumb_label, text_frame,
                             info_row, self._title_label, self._duration_label]
        for widget in clickable_widgets:
            widget.bind("<Button-1>", self._on_row_click)

    def _request_thumbnail(self) -> None:
        url = self._entry.thumbnail_url
        if not url:
            return
        self._thumbnail_loader.load(url, self._on_thumbnail_loaded)

    def _on_thumbnail_loaded(self, url: str, image: Optional[ctk.CTkImage]) -> None:
        if image is None or not self.winfo_exists():
            return
        self._thumb_label.configure(image=image)
        self._loaded_image = image

    def _on_row_click(self, _event=None) -> None:
        if self._checkbox.cget("state") == "normal":
            self._checkbox.toggle()

    def _handle_toggle(self) -> None:
        is_checked = self._checkbox.get() == 1
        self._is_selected = is_checked
        self.configure(
            fg_color=COLOR_SURFACE_HOVER if is_checked else "transparent")
        if self._on_toggle is not None:
            self._on_toggle(self._entry.index, is_checked)
