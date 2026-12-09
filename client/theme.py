"""
HPH Meet – Google Meet Dark design system.

Shared by app shell and all views (login / lobby / room).
"""
from __future__ import annotations

import zlib
from tkinter import ttk

MEET_PALETTE = {
    "bg": "#202124",
    "surface": "#292a2d",
    "surface_alt": "#303134",
    "tile": "#3c4043",
    "tile_hover": "#4a4e52",
    "border": "#5f6368",
    "border_subtle": "#3c4043",
    "text": "#e8eaed",
    "muted": "#9aa0a6",
    "primary": "#1a73e8",
    "primary_hover": "#1b66c9",
    "accent": "#8ab4f8",
    "accent_bg": "#394457",
    "danger": "#ea4335",
    "danger_hover": "#d93025",
    "success": "#34a853",
    "warning": "#fbbc04",
    "badge_bg": "#18191b",
    # legacy aliases
    "panel": "#292a2d",
    "panel2": "#202124",
}

# ------------------------------ Typography ------------------------------ #
FONT_BRAND = ("Segoe UI", 18, "bold")
FONT_HERO = ("Segoe UI", 22, "bold")
FONT_TITLE = ("Segoe UI", 20, "bold")
FONT_H1 = ("Segoe UI", 15, "bold")
FONT_H2 = ("Segoe UI", 12, "bold")
FONT_BASE = ("Segoe UI", 10)
FONT_SMALL = ("Segoe UI", 9)
FONT_TINY = ("Segoe UI", 8, "bold")
FONT_DOCK = ("Segoe UI", 10, "bold")
FONT_AVATAR = ("Segoe UI", 26, "bold")

# ------------------------------- Avatars -------------------------------- #
AVATAR_COLORS = (
    "#1a73e8",
    "#ea4335",
    "#34a853",
    "#fbbc04",
    "#a142f4",
    "#0097a7",
    "#e8710a",
    "#e52592",
)


def avatar_color(name: str) -> str:
    """Deterministic (process-stable) Google color for a username."""
    key = (name or "").strip().lower().encode("utf-8")
    return AVATAR_COLORS[zlib.crc32(key) % len(AVATAR_COLORS)]


def avatar_initial(name: str) -> str:
    """Uppercase first non-space character, or '?'."""
    for ch in name or "":
        if not ch.isspace():
            return ch.upper()
    return "?"


# --------------------------- Canvas helpers ----------------------------- #
def draw_rounded_rect(canvas, x1, y1, x2, y2, radius=14, **kwargs):
    """Draw a smooth rounded rectangle on a tk.Canvas; returns the item id."""
    if x2 < x1:
        x1, x2 = x2, x1
    if y2 < y1:
        y1, y2 = y2, y1
    r = max(0, min(radius, (x2 - x1) / 2, (y2 - y1) / 2))
    pts = [
        x1 + r, y1,
        x1 + r, y1,
        x2 - r, y1,
        x2 - r, y1,
        x2, y1,
        x2, y1 + r,
        x2, y1 + r,
        x2, y2 - r,
        x2, y2 - r,
        x2, y2,
        x2 - r, y2,
        x2 - r, y2,
        x1 + r, y2,
        x1 + r, y2,
        x1, y2,
        x1, y2 - r,
        x1, y2 - r,
        x1, y1 + r,
        x1, y1 + r,
        x1, y1,
    ]
    kwargs.setdefault("smooth", True)
    return canvas.create_polygon(pts, **kwargs)


# ------------------------------ ttk theme ------------------------------- #
def _button(style: ttk.Style, name: str, bg: str, fg: str, hover: str, padding,
            disabled_bg: str | None = None, disabled_fg: str | None = None,
            hover_fg: str | None = None, font=FONT_BASE) -> None:
    style.configure(
        name,
        background=bg,
        foreground=fg,
        font=font,
        padding=padding,
        borderwidth=0,
        focusthickness=0,
        focuscolor=bg,
        relief="flat",
        anchor="center",
    )
    bg_map = [("pressed", hover), ("active", hover)]
    fg_map = []
    if disabled_bg:
        bg_map.insert(0, ("disabled", disabled_bg))
    if disabled_fg:
        fg_map.append(("disabled", disabled_fg))
    if hover_fg:
        fg_map.extend([("pressed", hover_fg), ("active", hover_fg)])
    style.map(name, background=bg_map, foreground=fg_map, relief=[("pressed", "flat")])


def apply_meet_theme(style: ttk.Style) -> None:
    P = MEET_PALETTE
    try:
        style.theme_use("clam")
    except Exception:
        pass

    # Frames
    style.configure("TFrame", background=P["bg"])
    for n in ("Surface.TFrame", "Panel.TFrame", "Drawer.TFrame"):
        style.configure(n, background=P["surface"])
    for n in ("Panel2.TFrame", "Dock.TFrame"):
        style.configure(n, background=P["bg"])
    style.configure("Tile.TFrame", background=P["tile"])
    style.configure("Border.TFrame", background=P["border_subtle"])

    # Labels
    style.configure("TLabel", background=P["bg"], foreground=P["text"], font=FONT_BASE)
    style.configure("Heading.TLabel", font=FONT_H1)
    style.configure("Hero.TLabel", font=FONT_HERO)
    style.configure("Brand.TLabel", font=FONT_BRAND)
    style.configure("Muted.TLabel", background=P["bg"], foreground=P["muted"], font=FONT_SMALL)
    for n in ("Surface.TLabel", "Panel.TLabel"):
        style.configure(n, background=P["surface"], foreground=P["text"], font=FONT_BASE)
    style.configure("SurfaceMuted.TLabel", background=P["surface"], foreground=P["muted"], font=FONT_SMALL)
    style.configure("SurfaceHeading.TLabel", background=P["surface"], foreground=P["text"],
                    font=("Segoe UI", 13, "bold"))
    style.configure("PanelValue.TLabel", background=P["surface"], foreground=P["accent"],
                    font=("Segoe UI", 9, "bold"))
    style.configure("Dock.TLabel", background=P["bg"], foreground=P["text"], font=("Segoe UI", 10))
    style.configure("DockMuted.TLabel", background=P["bg"], foreground=P["muted"], font=("Segoe UI", 9))

    # Buttons
    _button(style, "TButton", P["tile"], P["text"], P["tile_hover"], (12, 8),
            disabled_bg=P["surface_alt"], disabled_fg=P["muted"])
    _button(style, "MeetSecondary.TButton", P["tile"], P["text"], P["tile_hover"], (12, 8),
            disabled_bg=P["surface_alt"], disabled_fg=P["muted"])
    for n in ("Primary.TButton", "MeetPrimary.TButton"):
        _button(style, n, P["primary"], "#ffffff", P["primary_hover"], (14, 9),
                disabled_bg=P["tile"], disabled_fg=P["muted"])
    for n, pad in (("Danger.TButton", (16, 9)), ("MeetDanger.TButton", (16, 9)),
                   ("MeetEndCall.TButton", (18, 9))):
        _button(style, n, P["danger"], "#ffffff", P["danger_hover"], pad,
                disabled_bg=P["tile"], disabled_fg=P["muted"])
    _button(style, "Success.TButton", P["success"], "#ffffff", "#2d9249", (14, 9))
    _button(style, "MeetMediaOn.TButton", P["tile"], P["text"], P["tile_hover"], (14, 9))
    _button(style, "MeetMediaOff.TButton", P["danger"], "#ffffff", P["danger_hover"], (14, 9))
    _button(style, "MeetIcon.TButton", P["bg"], P["text"], P["tile"], (10, 8))
    _button(style, "MeetIconActive.TButton", P["accent_bg"], P["accent"], "#46546b", (10, 8))
    _button(style, "MeetGhost.TButton", P["surface"], P["muted"], P["tile"], (8, 5),
            hover_fg=P["text"], font=FONT_SMALL)

    # Entry
    style.configure(
        "TEntry",
        fieldbackground=P["surface_alt"],
        foreground=P["text"],
        insertcolor=P["accent"],
        bordercolor=P["border"],
        lightcolor=P["accent"],
        darkcolor=P["border"],
        padding=(10, 8),
    )
    style.map("TEntry", bordercolor=[("focus", P["accent"])],
              fieldbackground=[("disabled", P["surface"])])

    # Scale
    style.configure(
        "Horizontal.TScale",
        background=P["surface"],
        troughcolor=P["tile"],
        bordercolor=P["surface"],
        lightcolor=P["accent"],
        darkcolor=P["accent"],
    )

    # Cards
    style.configure("Card.TLabelframe", background=P["surface"], foreground=P["text"], borderwidth=0)
    style.configure("Card.TLabelframe.Label", background=P["surface"], foreground=P["muted"], font=FONT_SMALL)
