"""Google Meet UI redesign regression tests (theme, LoginView, LobbyView, RoomView).

Uses a single module-scoped Tk root (with isolated child frames per test) so Tcl/Tk
never re-initializes mid-process on Windows and every UI test executes cleanly.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tkinter as tk
from tkinter import ttk
from typing import Any, List, Optional

import pytest

from client.gui_lobby import LobbyView
from client.gui_login import LoginView
from client.gui_room import RoomView
from client.theme import (
    AVATAR_COLORS,
    MEET_PALETTE,
    apply_meet_theme,
    avatar_color,
    avatar_initial,
    draw_rounded_rect,
)
from tests.conftest import PROJECT_ROOT


# --------------------------------------------------------------------------- #
# Helpers (uses session-scoped `tk_root` & per-test `tk_host` from conftest.py)
# --------------------------------------------------------------------------- #


class _StubApp:
    def __init__(self) -> None:
        self.username: Optional[str] = "hieu"
        self.room: Optional[str] = "design-sync"
        self.mic_gain: float = 1.8
        self.playback_volume: float = 1.5
        self.mic_on: bool = False
        self.client = type("FakeTCP", (), {"host": "127.0.0.1", "port": 8888})()
        self.calls: List[tuple] = []

    def do_login(self, user: str, email: str, host: Optional[str] = None) -> None:
        self.calls.append(("login", user, email, host))

    def do_logout(self) -> None:
        self.calls.append(("logout",))

    def refresh_rooms(self) -> None:
        self.calls.append(("refresh_rooms",))

    def create_room(self, name: str) -> None:
        self.calls.append(("create_room", name))

    def join_room(self, name: str) -> None:
        self.calls.append(("join_room", name))

    def leave_room(self) -> None:
        self.calls.append(("leave_room",))

    def send_chat(self, text: str) -> bool:
        self.calls.append(("chat", text))
        return True

    def toggle_mic(self) -> bool:
        self.mic_on = not self.mic_on
        self.calls.append(("toggle_mic", self.mic_on))
        return self.mic_on

    def set_mic_gain(self, gain: float) -> None:
        self.mic_gain = gain
        self.calls.append(("set_mic_gain", gain))

    def set_playback_volume(self, vol: float) -> None:
        self.playback_volume = vol
        self.calls.append(("set_playback_volume", vol))


# --------------------------------------------------------------------------- #
# 1. client/theme.py
# --------------------------------------------------------------------------- #
def test_meet_palette_core_google_colors():
    assert MEET_PALETTE["bg"] == "#202124"
    assert MEET_PALETTE["surface"] == "#292a2d"
    assert MEET_PALETTE["tile"] == "#3c4043"
    assert MEET_PALETTE["primary"] == "#1a73e8"
    assert MEET_PALETTE["danger"] == "#ea4335"
    assert MEET_PALETTE["success"] == "#34a853"
    assert MEET_PALETTE["accent"] == "#8ab4f8"
    assert MEET_PALETTE["panel"] == MEET_PALETTE["surface"]
    assert MEET_PALETTE["panel2"] == MEET_PALETTE["bg"]


def test_avatar_color_deterministic_across_processes():
    names = ["hieu", "huy", "Alice", "bob_42", "", "Nguyễn"]
    local = [avatar_color(n) for n in names]
    for c in local:
        assert c in AVATAR_COLORS
    assert local == [avatar_color(n) for n in names]
    assert avatar_color("Hieu ") == avatar_color("hieu")

    script = (
        "import sys, json; sys.path.insert(0, %r);"
        "from client.theme import avatar_color;"
        "print(json.dumps([avatar_color(n) for n in %r]))" % (str(PROJECT_ROOT), names)
    )
    outs = set()
    for seed in ("1", "12345"):
        proc = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(PROJECT_ROOT),
            capture_output=True,
            text=True,
            timeout=15,
            env={**os.environ, "PYTHONHASHSEED": seed},
        )
        assert proc.returncode == 0, proc.stderr
        outs.add(proc.stdout.strip())
    assert len(outs) == 1
    assert json.loads(outs.pop()) == local


def test_avatar_color_distributes_over_palette():
    used = {avatar_color(f"user{i}") for i in range(200)}
    assert len(used) >= 6


@pytest.mark.parametrize(
    "name, expected",
    [
        ("hieu", "H"),
        ("  huy", "H"),
        ("\talice", "A"),
        ("ăn", "Ă"),
        ("_bot", "_"),
        ("9lives", "9"),
        ("", "?"),
        ("   ", "?"),
        (None, "?"),
    ],
)
def test_avatar_initial_edge_cases(name, expected):
    assert avatar_initial(name) == expected


def test_draw_rounded_rect_tiny_normal_and_inverted_boxes(tk_host):
    cv = tk.Canvas(tk_host, width=300, height=200)
    boxes = [
        (10, 10, 210, 130, 14),
        (5, 5, 9, 8, 14),
        (50, 50, 50, 50, 14),
        (200, 150, 20, 30, 20),
        (0, 0, 40, 40, 999),
        (0, 0, 40, 40, -5),
    ]
    for x1, y1, x2, y2, r in boxes:
        item = draw_rounded_rect(cv, x1, y1, x2, y2, radius=r, fill="#3c4043", outline="#5f6368", tags="tile")
        assert isinstance(item, int)
        assert cv.type(item) == "polygon"
        coords = cv.coords(item)
        xs, ys = coords[0::2], coords[1::2]
        assert min(xs) >= min(x1, x2) - 1e-6 and max(xs) <= max(x1, x2) + 1e-6
        assert min(ys) >= min(y1, y2) - 1e-6 and max(ys) <= max(y1, y2) + 1e-6
    assert len(cv.find_withtag("tile")) == len(boxes)


MEET_STYLES = {
    "TFrame": MEET_PALETTE["bg"],
    "Surface.TFrame": MEET_PALETTE["surface"],
    "Panel.TFrame": MEET_PALETTE["surface"],
    "Drawer.TFrame": MEET_PALETTE["surface"],
    "Panel2.TFrame": MEET_PALETTE["bg"],
    "Dock.TFrame": MEET_PALETTE["bg"],
    "Tile.TFrame": MEET_PALETTE["tile"],
    "Border.TFrame": MEET_PALETTE["tile"],
    "TLabel": MEET_PALETTE["bg"],
    "Muted.TLabel": MEET_PALETTE["bg"],
    "Surface.TLabel": MEET_PALETTE["surface"],
    "Panel.TLabel": MEET_PALETTE["surface"],
    "SurfaceMuted.TLabel": MEET_PALETTE["surface"],
    "SurfaceHeading.TLabel": MEET_PALETTE["surface"],
    "PanelValue.TLabel": MEET_PALETTE["surface"],
    "Dock.TLabel": MEET_PALETTE["bg"],
    "DockMuted.TLabel": MEET_PALETTE["bg"],
    "TButton": MEET_PALETTE["tile"],
    "MeetSecondary.TButton": MEET_PALETTE["tile"],
    "Primary.TButton": MEET_PALETTE["primary"],
    "MeetPrimary.TButton": MEET_PALETTE["primary"],
    "Danger.TButton": MEET_PALETTE["danger"],
    "MeetDanger.TButton": MEET_PALETTE["danger"],
    "MeetEndCall.TButton": MEET_PALETTE["danger"],
    "Success.TButton": MEET_PALETTE["success"],
    "MeetMediaOn.TButton": MEET_PALETTE["tile"],
    "MeetMediaOff.TButton": MEET_PALETTE["danger"],
    "MeetIcon.TButton": MEET_PALETTE["bg"],
    "MeetIconActive.TButton": MEET_PALETTE["accent_bg"],
    "MeetGhost.TButton": MEET_PALETTE["surface"],
    "Card.TLabelframe": MEET_PALETTE["surface"],
    "Card.TLabelframe.Label": MEET_PALETTE["surface"],
    "Horizontal.TScale": MEET_PALETTE["surface"],
}


def test_apply_meet_theme_configures_all_styles(tk_root, tk_host):
    style = ttk.Style(tk_root)
    apply_meet_theme(style)
    apply_meet_theme(style)
    assert style.theme_use() == "clam"
    for name, bg in MEET_STYLES.items():
        assert str(style.lookup(name, "background")).lower() == bg, name
    assert str(style.lookup("TEntry", "fieldbackground")).lower() == MEET_PALETTE["surface_alt"]
    assert str(style.lookup("MeetPrimary.TButton", "foreground")).lower() == "#ffffff"
    assert str(style.lookup("MeetIconActive.TButton", "foreground")).lower() == MEET_PALETTE["accent"]
    for name in MEET_STYLES:
        if name.endswith(".TButton"):
            ttk.Button(tk_host, text="x", style=name)
        elif name.endswith(".TLabel") or name == "TLabel":
            ttk.Label(tk_host, text="x", style=name)
        elif name.endswith(".TFrame") or name == "TFrame":
            ttk.Frame(tk_host, style=name)


# --------------------------------------------------------------------------- #
# 2. LoginView
# --------------------------------------------------------------------------- #
def test_login_view_google_meet_validation_and_submit(tk_host):
    app = _StubApp()
    lv = LoginView(tk_host, app=app)
    lv.pack(fill=tk.BOTH, expand=True)

    assert lv.ent_host.value() == "127.0.0.1"
    assert "disabled" in lv.btn_ok.state()

    lv.ent_user.var.set("hieu_01")
    lv.ent_mail.var.set("Hieu@Example.COM")
    assert "disabled" not in lv.btn_ok.state()

    lv._submit()
    assert app.calls[-1] == ("login", "hieu_01", "hieu@example.com", "127.0.0.1")

    lv.set_status("Lỗi thử", ok=False)
    assert "Lỗi thử" in str(lv.status.cget("text"))
    lv.on_show()
    assert str(lv.status.cget("text")).strip() == ""


# --------------------------------------------------------------------------- #
# 3. LobbyView
# --------------------------------------------------------------------------- #
def test_lobby_view_meet_layout_rooms_and_timer_cleanup(tk_host):
    app = _StubApp()
    lobby = LobbyView(tk_host, app=app)
    lobby.pack(fill=tk.BOTH, expand=True)

    lobby.on_show()
    assert lobby.lbl_title.cget("text") == "hieu"
    assert ("refresh_rooms",) in app.calls
    assert lobby._refresh_job is not None
    assert lobby._clock_job is not None

    # Empty state vs populated state
    lobby.populate_rooms([])
    assert "0" in str(lobby.lbl_count.cget("text"))
    assert lobby.lst_rooms.size() == 0

    lobby.populate_rooms([{"name": "design-sync", "users": 3}, {"name": "standup", "users": 1}])
    assert "2" in str(lobby.lbl_count.cget("text"))
    assert lobby.lst_rooms.size() == 2

    # Quick join & create room
    lobby.ent_quick.insert(0, "standup")
    lobby._join_action()
    assert ("join_room", "standup") in app.calls

    lobby.ent_room.var.set("weekly_demo")
    lobby._create()
    assert ("create_room", "weekly_demo") in app.calls

    # Timers cancelled cleanly on hide
    lobby.on_hide()
    assert lobby._refresh_job is None
    assert lobby._clock_job is None


# --------------------------------------------------------------------------- #
# 4. RoomView (Avatar Tiles, Mixed Video, Collapsible Drawer, Unread Badge, Dock)
# --------------------------------------------------------------------------- #
def test_room_view_avatar_tiles_mixed_video_drawer_badge_and_cleanup(tk_root, tk_host):
    from PIL import Image

    app = _StubApp()
    rv = RoomView(tk_host, app=app)
    rv.pack(fill=tk.BOTH, expand=True)

    tk_root.geometry("1200x740")
    tk_root.update_idletasks()

    rv.set_room("design-sync")
    rv.set_participants(["hieu", "huy", "linh"])
    rv._in_room = True
    rv._start_clock()
    assert rv._clock_job is not None
    assert "3" in str(rv.btn_people.cget("text"))

    # 1) All remote participants cam OFF -> Avatar Tiles rendered on Canvas (ovals + rounded cards)
    rv._render_remotes_main({}, 840, 560)
    remote_items = rv.canvas.find_withtag("remote")
    assert remote_items, "Expected Google Meet avatar tiles on canvas when cameras are off"
    ovals = [i for i in remote_items if rv.canvas.type(i) == "oval"]
    assert len(ovals) == 2, f"Expected 2 remote avatar ovals (huy & linh), got {len(ovals)}"

    # 2) Mixed mode: 'huy' sends a real 16:9 frame while 'linh' keeps camera OFF -> 1 image + 1 avatar oval
    sample_img = Image.new("RGB", (640, 360), color=(45, 130, 220))
    rv._render_remotes_main({"huy": sample_img}, 840, 560)
    remote_items = rv.canvas.find_withtag("remote")
    images = [i for i in remote_items if rv.canvas.type(i) == "image"]
    ovals = [i for i in remote_items if rv.canvas.type(i) == "oval"]
    assert len(images) == 1
    assert len(ovals) == 1

    # 3) Local PiP renders and stays raised above remote items
    rv.cam_visible = True
    rv._render_local_main(sample_img, 840, 560)
    assert rv.canvas.find_withtag("local")

    # 4) Collapsible drawer toggling & unread chat badge
    assert rv._active_panel == "chat"
    rv.toggle_panel("people")
    assert rv._active_panel == "people"
    assert "Mọi người" in str(rv.lbl_drawer_title.cget("text"))

    # Incoming chat while on 'people' increments unread badge
    rv.append_chat("huy: Chào mọi người!")
    assert rv._unread_chat == 1
    assert "1" in str(rv.btn_chat.cget("text"))

    # Closing drawer sets _active_panel = None; another incoming message increments to 2
    rv.toggle_panel("people")
    assert rv._active_panel is None
    rv.append_chat("linh: Bắt đầu họp nhé")
    assert rv._unread_chat == 2
    assert "2" in str(rv.btn_chat.cget("text"))

    # Opening chat resets unread counter
    rv.toggle_panel("chat")
    assert rv._active_panel == "chat"
    assert rv._unread_chat == 0
    assert str(rv.btn_chat.cget("text")) == "💬"

    # 5) Audio mixer strip toggle & sliders
    assert rv._audio_bar_visible is True
    rv.toggle_audio_bar()
    assert rv._audio_bar_visible is False
    rv.toggle_audio_bar()
    assert rv._audio_bar_visible is True

    rv._on_mic_gain_slider("240")
    rv._on_playback_volume_slider("200")
    assert rv.lbl_mic_gain.cget("text") == "240%"
    assert rv.lbl_spk_vol.cget("text") == "200%"

    # 6) Copy room name button & clean reset_room timer cancellation
    rv._copy_room_name()
    rv.reset_room()
    assert rv._clock_job is None
    assert rv._render_job is None
    assert rv._copy_job is None
    assert rv._unread_chat == 0
    assert rv._participants == []
