"""
Main application window (CustomTkinter edition)
===============================================

A sidebar-driven layout:

::

    +--------+----------------------------+
    | Logo   |                            |
    | Title  |     Active tab content     |
    |        |                            |
    | [Video]|                            |
    | [List] |                            |
    |        |                            |
    | ...    |                            |
    | v2.0   |                            |
    +--------+----------------------------+

The sidebar holds two nav buttons. Clicking one swaps the content
panel and updates button styling so the active section is obvious.
"""

from __future__ import annotations

import queue
import sys
from typing import Optional

import customtkinter as ctk

# Read the version from the package's __init__.py. We use a try/except
# because the relative import path differs depending on whether ``src``
# is the top-level package (during unit tests) or a subpackage of the
# project root (when run via ``python main.py``).
try:
    from . import __version__ as _APP_VERSION
except ImportError:
    from src import __version__ as _APP_VERSION  # type: ignore[no-redef]

from .theme import (
    COLOR_ACCENT,
    COLOR_BG,
    COLOR_BORDER,
    COLOR_SIDEBAR,
    COLOR_SURFACE_HOVER,
    COLOR_TEXT,
    COLOR_TEXT_FAINT,
    COLOR_TEXT_MUTED,
    FONT_BODY_BOLD,
    FONT_SMALL,
    FONT_TITLE,
    HEIGHT_NAV_BUTTON,
    PAD_CARD,
    PAD_WINDOW,
    SIDEBAR_WIDTH,
)
from .tabs import PlaylistTab, VideoTab


class App(ctk.CTk):
    """The application window."""

    def __init__(self) -> None:
        super().__init__()

        import logging
        logging.getLogger(__name__).info("Media Team YT Downloader starting")

        # Thread-safe queues drained on the Tk main thread. Worker
        # threads must never call after()/widget methods directly.
        self._log_queue: "queue.Queue[tuple[str, str]]" = queue.Queue()
        self._main_queue: "queue.Queue" = queue.Queue()

        # --- Window chrome --------------------------------------------
        self.title("Media Team YT Downloader")
        # Keep the workspace usable on shorter laptop screens.
        screen_w = self.winfo_screenwidth()
        screen_h = self.winfo_screenheight()
        width = min(1180, max(870, screen_w - 80))
        height = min(940, max(580, screen_h - 100))
        self.geometry(f"{width}x{height}")
        self.minsize(870, 440)
        # Use the dark palette throughout.
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")  # we override colors manually

        self.configure(fg_color=COLOR_BG)

        # Root grid: sidebar | content. The content column expands.
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)

        # --- Build sidebar --------------------------------------------
        self._build_sidebar()

        # --- Build content area ---------------------------------------
        # Both tabs are always instantiated; we just raise/lower them
        # to switch. This keeps their state (logs, progress) alive when
        # the user flips back and forth.
        self.content_frame = ctk.CTkFrame(self, fg_color="transparent")
        self.content_frame.grid(row=0, column=1, sticky="nsew",
                                 padx=PAD_WINDOW, pady=PAD_WINDOW)
        self.content_frame.grid_rowconfigure(0, weight=1)
        self.content_frame.grid_columnconfigure(0, weight=1)

        self.video_tab = VideoTab(self.content_frame)
        self.video_tab.grid(row=0, column=0, sticky="nsew")

        self.playlist_tab = PlaylistTab(self.content_frame)
        self.playlist_tab.grid(row=0, column=0, sticky="nsew")

        # Video tab visible by default. Don't set ``_active_tab_name``
        # here - ``_show_tab`` needs to see a *different* value the
        # first time so it actually applies the active styling.
        self._active_tab_name = None
        self._show_tab("video")

        # Restore last-used folder/cookies/options, then start the
        # main-thread queue pumps (workers only enqueue messages).
        from . import settings
        self._app_settings = settings.load()
        self.video_tab.apply_settings(self._app_settings)
        self.playlist_tab.apply_settings(self._app_settings)
        self._drain_log_queue()
        self._drain_main_queue()

        # Graceful shutdown.
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # --- Auto-update yt-dlp ---------------------------------------
        # Check for updates in the background (at most once per 7 days).
        # The app launches immediately; the update runs silently.
        from .updater import check_and_update_async
        check_and_update_async(callback=self._on_update_check_done)

    def _on_update_check_done(self, new_version: Optional[str]) -> None:
        """Called from the updater thread when the check completes.

        If an update was applied, log it to both tabs' log views so the
        user knows yt-dlp was updated. Work is queued for the main thread.
        """
        if new_version is None:
            return  # No update needed or failed silently.
        self._main_queue.put(
            lambda: self._log_update(new_version))

    # ------------------------------------------------------------------
    # Manual yt-dlp update (sidebar button)
    # ------------------------------------------------------------------

    def _on_update_ytdlp_clicked(self) -> None:
        """Run the system yt-dlp updater in a background thread."""
        from . import updater

        self.update_ytdlp_btn.configure(state="disabled",
                                        text="Updating...")
        self._log_to_both("Checking for yt-dlp updates...", "muted")
        updater.update_now(
            callback=lambda ok, msg: self._main_queue.put(
                lambda ok=ok, msg=msg: self._on_manual_update_done(ok, msg)),
            log=lambda line: self._main_queue.put(
                lambda line=line: self._log_to_both(line, "muted")),
        )

    def _on_manual_update_done(self, ok: bool, message: str) -> None:
        """Re-enable the button and report the result (main thread)."""
        level = "success" if ok else "error"
        try:
            self.update_ytdlp_btn.configure(state="normal",
                                            text="Update yt-dlp")
        except Exception:  # noqa: BLE001
            pass
        self._log_to_both(message, level)
        if ok:
            # Refresh the sidebar version label.
            new_version = self._ytdlp_engine.get_version()
            if new_version:
                self._log_to_both(
                    f"Using system yt-dlp {new_version}.", "info")

    def _log_update(self, new_version: str) -> None:
        """Log the yt-dlp update to both tabs (runs on main thread)."""
        msg = f"yt-dlp auto-updated to {new_version}. New downloads will use it immediately."
        self._log_to_both(msg, "info")

    def _log_to_both(self, msg: str, level: str = "info") -> None:
        """Queue a message for both tabs' log views (thread-safe)."""
        self._log_queue.put((msg, level))

    def _drain_log_queue(self) -> None:
        """Main thread: append queued log lines, then reschedule."""
        try:
            while True:
                msg, level = self._log_queue.get_nowait()
                self._log_to_both_impl(msg, level)
        except queue.Empty:
            pass
        except Exception:  # noqa: BLE001
            pass
        finally:
            try:
                self.after(100, self._drain_log_queue)
            except Exception:  # noqa: BLE001
                pass

    def _drain_main_queue(self) -> None:
        """Main thread: run queued UI callbacks, then reschedule."""
        try:
            while True:
                callback = self._main_queue.get_nowait()
                try:
                    callback()
                except Exception:  # noqa: BLE001
                    pass
        except queue.Empty:
            pass
        finally:
            try:
                self.after(50, self._drain_main_queue)
            except Exception:  # noqa: BLE001
                pass

    def _log_to_both_impl(self, msg: str, level: str) -> None:
        """Actual logging (runs on main thread)."""
        try:
            self.video_tab.log_view.append(msg, level)
        except Exception:  # noqa: BLE001
            pass
        try:
            self.playlist_tab.log_view.append(msg, level)
        except Exception:  # noqa: BLE001
            pass


    # ------------------------------------------------------------------
    # Sidebar construction
    # ------------------------------------------------------------------

    def _build_sidebar(self) -> None:
        sidebar = ctk.CTkFrame(self, fg_color=COLOR_SIDEBAR,
                               corner_radius=0)
        sidebar.grid(row=0, column=0, sticky="nsew")
        sidebar.grid_propagate(False)
        sidebar.configure(width=SIDEBAR_WIDTH)
        sidebar.grid_rowconfigure(3, weight=1)
        sidebar.grid_columnconfigure(0, weight=1)

        ctk.CTkLabel(sidebar, text="Media Team", font=(FONT_TITLE[0], 22, "bold"),
                     text_color=COLOR_TEXT, anchor="w").grid(
            row=0, column=0, sticky="ew", padx=PAD_CARD, pady=(24, 0))
        ctk.CTkLabel(sidebar, text="YouTube Downloader", font=FONT_SMALL,
                     text_color=COLOR_TEXT_MUTED, anchor="w").grid(
            row=1, column=0, sticky="ew", padx=PAD_CARD, pady=(0, 22))
        nav_frame = ctk.CTkFrame(sidebar, fg_color="transparent")
        nav_frame.grid(row=2, column=0, sticky="ew", padx=12)
        nav_frame.grid_columnconfigure(0, weight=1)

        self.nav_video_btn = ctk.CTkButton(
            nav_frame,
            text="Single video",
            font=FONT_BODY_BOLD,
            height=HEIGHT_NAV_BUTTON, corner_radius=8,
            fg_color="transparent", hover_color=COLOR_SURFACE_HOVER,
            text_color=COLOR_TEXT,
            anchor="w",
            command=lambda: self._show_tab("video"),
        )
        self.nav_video_btn.grid(row=0, column=0, sticky="ew", pady=(0, 6))

        self.nav_playlist_btn = ctk.CTkButton(
            nav_frame,
            text="Playlist",
            font=FONT_BODY_BOLD,
            height=HEIGHT_NAV_BUTTON, corner_radius=8,
            fg_color="transparent", hover_color=COLOR_SURFACE_HOVER,
            text_color=COLOR_TEXT,
            anchor="w",
            command=lambda: self._show_tab("playlist"),
        )
        self.nav_playlist_btn.grid(row=1, column=0, sticky="ew")

        tools_frame = ctk.CTkFrame(sidebar, fg_color="transparent")
        tools_frame.grid(row=4, column=0, sticky="ew", padx=12, pady=12)
        tools_frame.grid_columnconfigure(0, weight=1)
        ctk.CTkFrame(tools_frame, fg_color=COLOR_BORDER, height=1).grid(
            row=0, column=0, sticky="ew", pady=(0, 8))
        # --- yt-dlp engine status + manual update button ---------------
        from . import ytdlp_engine
        self._ytdlp_engine = ytdlp_engine

        engine_version = ytdlp_engine.get_version()
        if engine_version:
            engine_label = f"yt-dlp {engine_version}"
            engine_color = COLOR_TEXT_MUTED
        else:
            engine_label = "yt-dlp · bundled"
            engine_color = COLOR_TEXT_MUTED

        ctk.CTkLabel(
            tools_frame, text=engine_label,
            font=FONT_SMALL, text_color=engine_color, anchor="w",
        ).grid(row=2, column=0, sticky="ew", pady=(10, 2))

        self.update_ytdlp_btn = ctk.CTkButton(
            tools_frame,
            text="Update yt-dlp",
            font=FONT_SMALL,
            height=28, corner_radius=8,
            fg_color="transparent",
            hover_color=COLOR_SURFACE_HOVER,
            border_width=1, border_color=COLOR_BORDER,
            text_color=COLOR_TEXT,
            anchor="w",
            command=self._on_update_ytdlp_clicked,
        )
        self.update_ytdlp_btn.grid(row=3, column=0, sticky="ew", pady=(0, 6))

        ctk.CTkLabel(
            tools_frame, text=f"v{_APP_VERSION}", anchor="w",
            font=FONT_SMALL, text_color=COLOR_TEXT_FAINT,
        ).grid(row=4, column=0, sticky="ew")

    # ------------------------------------------------------------------
    # Tab switching
    # ------------------------------------------------------------------

    def _show_tab(self, name: str) -> None:
        """Show the requested tab and update nav button styling."""
        if name == self._active_tab_name:
            return
        self._active_tab_name = name

        if name == "video":
            self.video_tab.tkraise()
            self.nav_video_btn.configure(fg_color=COLOR_ACCENT,
                                         text_color="#ffffff")
            self.nav_playlist_btn.configure(fg_color="transparent",
                                            text_color=COLOR_TEXT)
        else:
            self.playlist_tab.tkraise()
            self.nav_playlist_btn.configure(fg_color=COLOR_ACCENT,
                                            text_color="#ffffff")
            self.nav_video_btn.configure(fg_color="transparent",
                                         text_color=COLOR_TEXT)

    # ------------------------------------------------------------------
    # Shutdown
    # ------------------------------------------------------------------

    def _on_close(self) -> None:
        """Persist settings, ask active jobs to cancel, then destroy."""
        try:
            self.video_tab.persist_settings()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.playlist_tab.persist_settings()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.video_tab.request_cancel()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.playlist_tab.request_cancel()
        except Exception:  # noqa: BLE001
            pass
        self.destroy()


def main() -> int:
    """Entry point used by ``python main.py``."""
    app = App()
    try:
        app.mainloop()
    except KeyboardInterrupt:
        app._on_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
