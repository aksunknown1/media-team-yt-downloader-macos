"""
Entry point for the YouTube Downloader (CustomTkinter edition).

Run with::

    python main.py
"""

from __future__ import annotations

import sys

from src.logging_setup import setup_logging

if __name__ == "__main__":
    from src.app import main

    setup_logging()
    sys.exit(main())
