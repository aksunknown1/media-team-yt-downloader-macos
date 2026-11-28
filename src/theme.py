"""Colors, typography, and spacing for the native desktop workspace."""

from __future__ import annotations

import sys

# ---------------------------------------------------------------------------
# Color palette
# ---------------------------------------------------------------------------
# Inspired by modern dark UIs (Linear, Vercel, Tokyo Night). Hex strings
# are used directly because CustomTkinter accepts them everywhere.

# App background - the "lowest" layer.
COLOR_BG = "#101419"
# Sidebar - slightly lighter than the app background for separation.
COLOR_SIDEBAR = "#171D24"
# Surface - cards, inputs, raised panels.
COLOR_SURFACE = "#1C242D"
# Surface hover state - used for buttons and list rows.
COLOR_SURFACE_HOVER = "#26323E"
# Border between cards / inputs.
COLOR_BORDER = "#394756"

# Accent (primary action) and its hover state.
COLOR_ACCENT = "#2E6FCE"
COLOR_ACCENT_HOVER = "#367ADD"

# Status colors - used in StatusPill, log messages, progress highlights.
COLOR_SUCCESS = "#4ade80"
COLOR_SUCCESS_HOVER = "#3dcb6f"
COLOR_ERROR = "#f87171"
COLOR_ERROR_HOVER = "#ef5f5f"
COLOR_WARNING = "#fbbf24"
COLOR_INFO = "#22d3ee"

# Text colors - layered for hierarchy.
COLOR_TEXT = "#EEF2F8"        # primary
COLOR_TEXT_MUTED = "#B5C2D0"  # secondary, labels
COLOR_TEXT_FAINT = "#8899AD"  # tertiary, hints

# Quality chip colors - subtle tints per quality tier.
COLOR_QUALITY_BEST = "#a78bfa"   # purple
COLOR_QUALITY_HD = "#22d3ee"     # cyan
COLOR_QUALITY_SD = "#4ade80"     # green
COLOR_QUALITY_AUDIO = "#fbbf24"  # amber


# ---------------------------------------------------------------------------
# Typography
# ---------------------------------------------------------------------------
FONT_FAMILY = {"win32": "Segoe UI", "darwin": "Helvetica Neue"}.get(
    sys.platform, "DejaVu Sans")

# Font sizes (in points).
FONT_SIZE_TITLE = 25      # app name in sidebar
FONT_SIZE_HEADING = 16    # card titles
FONT_SIZE_SUBHEAD = 13    # section labels above inputs
FONT_SIZE_BODY = 12       # main body text
FONT_SIZE_SMALL = 11      # hints, footers
FONT_SIZE_MONO = 11       # log widget

# Named font tuples - components use these directly.
FONT_TITLE = (FONT_FAMILY, FONT_SIZE_TITLE, "bold")
FONT_HEADING = (FONT_FAMILY, FONT_SIZE_HEADING, "bold")
FONT_SUBHEAD = (FONT_FAMILY, FONT_SIZE_SUBHEAD, "bold")
FONT_BODY = (FONT_FAMILY, FONT_SIZE_BODY)
FONT_BODY_BOLD = (FONT_FAMILY, FONT_SIZE_BODY, "bold")
FONT_SMALL = (FONT_FAMILY, FONT_SIZE_SMALL)
FONT_MONO = ("Consolas", FONT_SIZE_MONO)  # monospace for logs


# ---------------------------------------------------------------------------
# Spacing & shape
# ---------------------------------------------------------------------------

# Padding inside cards.
PAD_CARD = 16
# Padding around the whole window.
PAD_WINDOW = 20
# Vertical gap between stacked elements.
GAP_ELEMENT = 8
# Vertical gap between major sections.
GAP_SECTION = 16
# Sidebar width in pixels.
SIDEBAR_WIDTH = 190

# Corner radii - rounded but not bubbly.
RADIUS_CARD = 12
RADIUS_BUTTON = 8
RADIUS_INPUT = 8
RADIUS_PILL = 999  # fully rounded

# Standard widget heights.
HEIGHT_BUTTON = 38
HEIGHT_INPUT = 38
HEIGHT_NAV_BUTTON = 44


# ---------------------------------------------------------------------------
# Convenience: map a quality internal value to its chip color
# ---------------------------------------------------------------------------

QUALITY_COLORS = {
    "best": COLOR_QUALITY_BEST,
    "1080p": COLOR_QUALITY_HD,
    "720p": COLOR_QUALITY_SD,
    "audio": COLOR_QUALITY_AUDIO,
}
