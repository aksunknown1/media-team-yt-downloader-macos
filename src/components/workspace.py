"""The native desktop workspace's shared headers and disclosure controls."""
import customtkinter as ctk

from ..theme import (
    COLOR_BORDER, COLOR_SURFACE_HOVER, COLOR_TEXT, COLOR_TEXT_MUTED,
    FONT_BODY, FONT_SMALL, FONT_TITLE,
)


def workspace_heading(parent, title, description):
    header = ctk.CTkFrame(parent, fg_color="transparent")
    header.pack(fill="x", pady=(0, 16))
    for text, font, color in ((title, FONT_TITLE, COLOR_TEXT),
                              (description, FONT_BODY, COLOR_TEXT_MUTED)):
        ctk.CTkLabel(header, text=text, font=font, text_color=color,
                     anchor="w").pack(fill="x")


def disclosure(parent, label, child, row):
    def toggle():
        if child.winfo_manager():
            child.grid_remove()
            button.configure(text=f"Show {label}")
        else:
            child.grid()
            button.configure(text=f"Hide {label}")

    child.grid_remove()
    button = ctk.CTkButton(parent, text=f"Show {label}", fg_color=COLOR_SURFACE_HOVER,
                           hover_color=COLOR_BORDER, text_color=COLOR_TEXT,
                           height=26, font=FONT_SMALL, command=toggle)
    button.grid(row=row, column=0, sticky="w", pady=(4, 8))
    return button
