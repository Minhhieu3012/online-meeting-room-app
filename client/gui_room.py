"""
RoomView – phòng họp kiểu Google Meet: sân khấu video (tile người tham gia + avatar),
ngăn kéo phải thu gọn được (Chat / Mọi người), thanh âm thanh và dock điều khiển phía dưới.
- Soft-import Pillow (PIL), OpenCV (cv2), NumPy và VideoCallClient để app không crash khi thiếu thư viện media.
- Thread-safe hoàn toàn với Tkinter: các callback từ luồng nền chỉ decode & lưu buffer dưới Lock;
  mọi thao tác ImageTk/Canvas chạy trên Tk main thread qua vòng lặp self.after(33, ...).
- Sử dụng đúng cổng UDP video: client.config.UDP_PORT_VIDEO (10000).
"""
from __future__ import annotations

import inspect
import io
import logging
import math
import queue
import threading
import time
import tkinter as tk
from tkinter import font as tkfont
from tkinter import messagebox, ttk
from typing import Any, Dict, List, Optional, Tuple

try:
    from PIL import Image, ImageTk
except ImportError:
    Image = None  # type: ignore[assignment]
    ImageTk = None  # type: ignore[assignment]

try:
    import cv2
except ImportError:
    cv2 = None  # type: ignore[assignment]

try:
    import numpy as np
except ImportError:
    np = None  # type: ignore[assignment]

try:
    from media.video_call import VideoCallClient
except Exception:
    VideoCallClient = None  # type: ignore[assignment]

try:
    from client import config as config_client
except Exception:
    config_client = None  # type: ignore[assignment]

try:
    from client.theme import (
        FONT_AVATAR,
        FONT_BASE,
        FONT_H2,
        FONT_SMALL,
        FONT_TINY,
        MEET_PALETTE,
        avatar_color,
        avatar_initial,
        draw_rounded_rect,
    )
except Exception:  # fallback khi chạy trực tiếp file
    from theme import (  # type: ignore[no-redef]
        FONT_AVATAR,
        FONT_BASE,
        FONT_H2,
        FONT_SMALL,
        FONT_TINY,
        MEET_PALETTE,
        avatar_color,
        avatar_initial,
        draw_rounded_rect,
    )

logger = logging.getLogger("HPH-RoomView")

# ------------------------------ Google Meet colors ------------------------------ #
C_BG = MEET_PALETTE.get("bg", "#202124")
C_SURFACE = MEET_PALETTE.get("surface", "#292a2d")
C_SURFACE_ALT = MEET_PALETTE.get("surface_alt", "#303134")
C_TILE = MEET_PALETTE.get("tile", "#3c4043")
C_BORDER = MEET_PALETTE.get("border", "#5f6368")
C_TEXT = MEET_PALETTE.get("text", "#e8eaed")
C_MUTED = MEET_PALETTE.get("muted", "#9aa0a6")
C_ACCENT = MEET_PALETTE.get("accent", "#8ab4f8")
C_ACCENT_BG = MEET_PALETTE.get("accent_bg", "#394457")
C_BADGE = MEET_PALETTE.get("badge_bg", "#18191b")
C_WARN = MEET_PALETTE.get("warning", "#fbbc04")
C_MEDIA = "#f28b82"

FONT_OVERLAY = ("Segoe UI", 10, "bold")
FONT_PIP_BADGE = ("Segoe UI", 8, "bold")
FONT_NOTICE = ("Segoe UI", 10)
FONT_CHAT = ("Segoe UI", 10)
FONT_CHAT_BOLD = ("Segoe UI", 10, "bold")
FONT_CHAT_ITALIC = ("Segoe UI", 9, "italic")
DEFAULT_UDP_PORT_VIDEO = 10000
RENDER_INTERVAL_MS = 33
CLOCK_INTERVAL_MS = 1000
DEFAULT_MIC_GAIN_PCT = 180
DEFAULT_SPK_VOL_PCT = 150
DRAWER_WIDTH = 310
TITLE_MAX_CHARS = 16
SELF_TILE_KEY = "\x00self"

INFO_BANNER_TEXT = "Tin nhắn chỉ hiển thị cho người tham gia trong cuộc gọi hiện tại."
WAITING_HINT_TEXT = "Đang chờ người khác tham gia..."
CAM_OFF_CAPTION = "Camera đang tắt"


def _supports_kwarg(fn: Any, name: str) -> bool:
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return True
    return name in params or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
    )


def _supports_token_kwarg(fn: Any) -> bool:
    return _supports_kwarg(fn, "token")


def _app_token(app: Any) -> str:
    app_dict = getattr(app, "__dict__", None)
    if isinstance(app_dict, dict) and "token" in app_dict:
        return str(app_dict.get("token") or "")
    try:
        return str(getattr(app, "token", "") or "")
    except RecursionError:
        return ""


def _app_media_key(app: Any) -> Optional[bytes]:
    app_dict = getattr(app, "__dict__", None)
    if isinstance(app_dict, dict) and "media_key" in app_dict:
        key = app_dict.get("media_key")
        return bytes(key) if isinstance(key, (bytes, bytearray)) else None
    try:
        key = getattr(app, "media_key", None)
        return bytes(key) if isinstance(key, (bytes, bytearray)) else None
    except RecursionError:
        return None


def compute_aspect_fit(
    src_w: int, src_h: int, box_w: int, box_h: int
) -> Tuple[int, int, int, int]:
    """Fit (src_w, src_h) proportionally inside (box_w, box_h) without stretching.

    Returns (fit_w, fit_h, offset_x, offset_y) centered within (box_w, box_h),
    always guaranteeing fit_w >= 1 and fit_h >= 1.
    """
    bw = max(1, int(box_w))
    bh = max(1, int(box_h))
    sw = max(1, int(src_w))
    sh = max(1, int(src_h))

    scale = min(bw / sw, bh / sh)
    fit_w = max(1, min(bw, int(round(sw * scale))))
    fit_h = max(1, min(bh, int(round(sh * scale))))
    offset_x = max(0, (bw - fit_w) // 2)
    offset_y = max(0, (bh - fit_h) // 2)
    return fit_w, fit_h, offset_x, offset_y


class RoomView(ttk.Frame):
    compute_aspect_fit = staticmethod(compute_aspect_fit)

    def __init__(self, parent, app) -> None:
        super().__init__(parent, style="TFrame")
        self.app = app
        self._room_name = "Phòng"
        self._count = 0
        self._participants: List[str] = []
        self._active_panel: Optional[str] = "chat"
        self._unread_chat: int = 0
        self._audio_bar_visible: bool = True
        self._clock_job: Optional[str] = None
        self._copy_job: Optional[str] = None
        self._label_font: Optional[Any] = None
        self._label_font_spec: Any = None

        init_mic_pct = max(
            50,
            min(
                400,
                int(round(float(getattr(self.app, "mic_gain", DEFAULT_MIC_GAIN_PCT / 100.0)) * 100)),
            ),
        )
        init_spk_pct = max(
            0,
            min(
                300,
                int(round(float(getattr(self.app, "playback_volume", DEFAULT_SPK_VOL_PCT / 100.0)) * 100)),
            ),
        )
        self.mic_gain_var = tk.DoubleVar(master=self, value=float(init_mic_pct))
        self.spk_vol_var = tk.DoubleVar(master=self, value=float(init_spk_pct))

        # Bottom-up packing: dock (bottom) -> audio strip -> stage row (fills the rest)
        self._build_dock()
        self._build_audio_bar(init_mic_pct, init_spk_pct)
        self._build_stage()

        # Video & thread-safe render state
        self.vclient: Optional[Any] = None
        self.cam_visible: bool = False
        self._in_room: bool = False
        self._render_job: Optional[str] = None
        self._last_canvas_size: Tuple[int, int] = (0, 0)
        self._notice_text: Optional[str] = None
        self._stage_dirty: bool = True

        self._frame_lock = threading.Lock()
        self._local_frame_rgb: Optional[Any] = None
        self._local_dirty: bool = False
        self._remote_frames: Dict[str, Any] = {}
        self._remote_dirty: bool = False
        self._error_queue: "queue.Queue[str]" = queue.Queue()
        self._last_video_error: Optional[str] = None

        # Tk main-thread PhotoImage references (kept alive to avoid GC flicker)
        self._local_imgtk: Optional[Any] = None
        self._remote_imgtk: Dict[str, Any] = {}

        self._apply_panel()
        self._refresh_audio_bar_visibility()
        self._refresh_dock()

    # ------------------- UI construction -------------------
    def _build_dock(self) -> None:
        self.dock = tk.Frame(self, bg=C_BG)
        self.dock.pack(side=tk.BOTTOM, fill=tk.X, padx=16, pady=10)
        self.dock.grid_columnconfigure(0, weight=1)
        self.dock.grid_columnconfigure(1, weight=0)
        self.dock.grid_columnconfigure(2, weight=1)

        # Left: clock | title + copy
        left = tk.Frame(self.dock, bg=C_BG)
        left.grid(row=0, column=0, sticky="w")
        self.lbl_clock = tk.Label(left, text=time.strftime("%H:%M"), bg=C_BG, fg=C_TEXT, font=FONT_BASE)
        self.lbl_clock.pack(side=tk.LEFT)
        tk.Label(left, text=" | ", bg=C_BG, fg=C_MUTED, font=FONT_BASE).pack(side=tk.LEFT)
        self.lbl_title = tk.Label(
            left, text=self._title_text(), bg=C_BG, fg=C_TEXT, font=("Segoe UI", 10, "bold")
        )
        self.lbl_title.pack(side=tk.LEFT)
        self.btn_copy_room = ttk.Button(
            left, text="📋", style="MeetIcon.TButton", command=self._copy_room_name, width=3
        )
        self.btn_copy_room.pack(side=tk.LEFT, padx=(4, 0))

        # Center: primary call controls
        center = tk.Frame(self.dock, bg=C_BG)
        center.grid(row=0, column=1, sticky="n", padx=8)
        self.btn_mic = ttk.Button(
            center, text="🎙  Bật mic", style="MeetMediaOff.TButton", command=self._toggle_mic
        )
        self.btn_cam = ttk.Button(
            center, text="🎥  Bật cam", style="MeetMediaOff.TButton", command=self._toggle_cam
        )
        self.btn_audio_bar = ttk.Button(
            center, text="🎚  Âm thanh", style="MeetIconActive.TButton", command=self.toggle_audio_bar
        )
        self.btn_leave = ttk.Button(
            center, text="📞  Rời phòng", style="MeetEndCall.TButton", command=self.app.leave_room
        )
        self.btn_mic.pack(side=tk.LEFT, padx=3)
        self.btn_cam.pack(side=tk.LEFT, padx=3)
        self.btn_audio_bar.pack(side=tk.LEFT, padx=3)
        self.btn_leave.pack(side=tk.LEFT, padx=(8, 0))

        # Right: drawer toggles
        right = tk.Frame(self.dock, bg=C_BG)
        right.grid(row=0, column=2, sticky="e")
        self.btn_people = ttk.Button(
            right, text="👥  0", style="MeetIcon.TButton", command=lambda: self.toggle_panel("people")
        )
        self.btn_chat = ttk.Button(
            right, text="💬", style="MeetIcon.TButton", command=lambda: self.toggle_panel("chat")
        )
        self.btn_people.pack(side=tk.LEFT, padx=2)
        self.btn_chat.pack(side=tk.LEFT, padx=2)

    def _build_audio_bar(self, init_mic_pct: int, init_spk_pct: int) -> None:
        self.audio_bar = tk.Frame(self, bg=C_SURFACE)
        self.audio_bar.pack(side=tk.BOTTOM, fill=tk.X, padx=12, pady=(0, 2))
        inner = tk.Frame(self.audio_bar, bg=C_SURFACE)
        inner.pack(pady=6)

        self.lbl_mic_caption = tk.Label(
            inner, text="🎙 Khuếch đại Mic:", bg=C_SURFACE, fg=C_MUTED, font=FONT_SMALL
        )
        self.lbl_mic_caption.pack(side=tk.LEFT, padx=(0, 6))
        self.scale_mic = ttk.Scale(
            inner,
            from_=50,
            to=400,
            orient=tk.HORIZONTAL,
            length=150,
            variable=self.mic_gain_var,
        )
        self.scale_mic.pack(side=tk.LEFT)
        self.lbl_mic_gain = tk.Label(
            inner,
            text=f"{init_mic_pct}%",
            width=5,
            anchor=tk.E,
            bg=C_SURFACE,
            fg=C_ACCENT,
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_mic_gain.pack(side=tk.LEFT, padx=(4, 0))

        tk.Frame(inner, bg=C_TILE, width=1, height=20).pack(side=tk.LEFT, padx=16)

        self.lbl_spk_caption = tk.Label(
            inner, text="🔊 Âm lượng Loa:", bg=C_SURFACE, fg=C_MUTED, font=FONT_SMALL
        )
        self.lbl_spk_caption.pack(side=tk.LEFT, padx=(0, 6))
        self.scale_spk = ttk.Scale(
            inner,
            from_=0,
            to=300,
            orient=tk.HORIZONTAL,
            length=150,
            variable=self.spk_vol_var,
        )
        self.scale_spk.pack(side=tk.LEFT)
        self.lbl_spk_vol = tk.Label(
            inner,
            text=f"{init_spk_pct}%",
            width=5,
            anchor=tk.E,
            bg=C_SURFACE,
            fg=C_ACCENT,
            font=("Segoe UI", 9, "bold"),
        )
        self.lbl_spk_vol.pack(side=tk.LEFT, padx=(4, 0))

        self.scale_mic.configure(command=self._on_mic_gain_slider)
        self.scale_spk.configure(command=self._on_playback_volume_slider)

    def _build_stage(self) -> None:
        self.stage_row = tk.Frame(self, bg=C_BG)
        self.stage_row.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=12, pady=(12, 4))

        self.canvas = tk.Canvas(
            self.stage_row, bg=C_BG, highlightthickness=0, bd=0, width=1, height=1
        )
        self.canvas.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

        # Collapsible right drawer (1px #3c4043 border around #292a2d body)
        self.drawer_frame = tk.Frame(self.stage_row, bg=C_TILE, width=DRAWER_WIDTH)
        self.drawer_frame.pack_propagate(False)
        body = tk.Frame(self.drawer_frame, bg=C_SURFACE)
        body.pack(fill=tk.BOTH, expand=True, padx=1, pady=1)

        header = tk.Frame(body, bg=C_SURFACE)
        header.pack(side=tk.TOP, fill=tk.X, padx=(16, 8), pady=(10, 6))
        self.lbl_drawer_title = tk.Label(
            header, text="Tin nhắn trong cuộc gọi", bg=C_SURFACE, fg=C_TEXT, font=FONT_H2, anchor="w"
        )
        self.lbl_drawer_title.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.btn_drawer_close = ttk.Button(
            header, text="✕", style="MeetGhost.TButton", command=self.close_drawer, width=3
        )
        self.btn_drawer_close.pack(side=tk.RIGHT)

        content = tk.Frame(body, bg=C_SURFACE)
        content.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

        # ---- Chat panel ----
        self.chat_panel = tk.Frame(content, bg=C_SURFACE)
        banner = tk.Frame(self.chat_panel, bg=C_SURFACE_ALT)
        banner.pack(side=tk.TOP, fill=tk.X, padx=12, pady=(0, 6))
        tk.Label(
            banner,
            text=INFO_BANNER_TEXT,
            bg=C_SURFACE_ALT,
            fg=C_MUTED,
            font=("Segoe UI", 8),
            wraplength=DRAWER_WIDTH - 60,
            justify=tk.LEFT,
            anchor="w",
        ).pack(fill=tk.X, padx=8, pady=6)

        pill = tk.Frame(self.chat_panel, bg=C_SURFACE_ALT)
        pill.pack(side=tk.BOTTOM, fill=tk.X, padx=12, pady=(6, 12))
        self.ent_chat = tk.Entry(
            pill,
            bg=C_SURFACE_ALT,
            fg=C_TEXT,
            insertbackground=C_ACCENT,
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            font=FONT_CHAT,
        )
        self.ent_chat.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(10, 4), pady=6, ipady=3)
        self.ent_chat.bind("<Return>", lambda e: self._send_chat())
        self.btn_send = ttk.Button(
            pill, text="Gửi ➤", style="MeetPrimary.TButton", command=self._send_chat
        )
        self.btn_send.pack(side=tk.RIGHT, padx=(0, 4), pady=3)

        self.txt_chat = tk.Text(
            self.chat_panel,
            width=1,
            height=1,
            bg=C_SURFACE,
            fg=C_TEXT,
            insertbackground=C_TEXT,
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            padx=10,
            pady=8,
            font=FONT_CHAT,
            wrap=tk.WORD,
            spacing1=2,
            spacing3=2,
        )
        self.txt_chat.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=(2, 2))
        self.txt_chat.tag_configure("system", foreground=C_MUTED, font=FONT_CHAT_ITALIC)
        self.txt_chat.tag_configure("self", foreground=C_ACCENT, font=FONT_CHAT_BOLD)
        self.txt_chat.tag_configure("peer", foreground=C_TEXT, font=FONT_CHAT_BOLD)
        self.txt_chat.tag_configure("dm", foreground=C_WARN)
        self.txt_chat.tag_configure("media", foreground=C_MEDIA)
        self.txt_chat.configure(state=tk.DISABLED)

        # ---- People panel ----
        self.people_panel = tk.Frame(content, bg=C_SURFACE)
        self.lbl_people_sub = tk.Label(
            self.people_panel,
            text="0 người tham gia",
            bg=C_SURFACE,
            fg=C_MUTED,
            font=FONT_SMALL,
            anchor="w",
        )
        self.lbl_people_sub.pack(side=tk.TOP, fill=tk.X, padx=16, pady=(0, 6))
        self.lst_users = tk.Listbox(
            self.people_panel,
            width=1,
            height=1,
            bg=C_SURFACE,
            fg=C_TEXT,
            selectbackground=C_ACCENT_BG,
            selectforeground=C_ACCENT,
            font=FONT_CHAT,
            relief=tk.FLAT,
            bd=0,
            highlightthickness=0,
            activestyle="none",
        )
        self.lst_users.pack(side=tk.TOP, fill=tk.BOTH, expand=True, padx=(12, 8), pady=(0, 10))

    # ------------------- Drawer & dock state -------------------
    def toggle_panel(self, name: str) -> None:
        if name not in ("chat", "people"):
            return
        if self._active_panel == name:
            self.close_drawer()
        else:
            self._active_panel = name
            self._apply_panel()

    def close_drawer(self) -> None:
        self._active_panel = None
        self._apply_panel()

    def _apply_panel(self) -> None:
        panel = self._active_panel
        if panel == "chat":
            self._unread_chat = 0
        self._stage_dirty = True

        if panel is None:
            self.drawer_frame.pack_forget()
        else:
            if not self.drawer_frame.winfo_manager():
                self.drawer_frame.pack(
                    side=tk.RIGHT, fill=tk.Y, padx=(12, 0), before=self.canvas
                )
            if panel == "chat":
                self.people_panel.pack_forget()
                self.chat_panel.pack(fill=tk.BOTH, expand=True)
            else:
                self.chat_panel.pack_forget()
                self.people_panel.pack(fill=tk.BOTH, expand=True)
        self._refresh_drawer_title()
        self._refresh_dock()

    def _refresh_drawer_title(self) -> None:
        if self._active_panel == "people":
            self.lbl_drawer_title.configure(text=f"Mọi người ({self._count})")
        else:
            self.lbl_drawer_title.configure(text="Tin nhắn trong cuộc gọi")
        self.lbl_people_sub.configure(text=f"{self._count} người tham gia")

    def _refresh_dock(self) -> None:
        self.btn_people.configure(
            text=f"👥  {self._count}",
            style="MeetIconActive.TButton" if self._active_panel == "people" else "MeetIcon.TButton",
        )
        chat_text = f"💬 {self._unread_chat}" if self._unread_chat > 0 else "💬"
        self.btn_chat.configure(
            text=chat_text,
            style="MeetIconActive.TButton" if self._active_panel == "chat" else "MeetIcon.TButton",
        )

    def toggle_audio_bar(self) -> None:
        self._audio_bar_visible = not self._audio_bar_visible
        self._refresh_audio_bar_visibility()

    def _refresh_audio_bar_visibility(self) -> None:
        if self._audio_bar_visible:
            if not self.audio_bar.winfo_manager():
                self.audio_bar.pack(
                    side=tk.BOTTOM, fill=tk.X, padx=12, pady=(0, 2), before=self.stage_row
                )
        else:
            self.audio_bar.pack_forget()
        self.btn_audio_bar.configure(
            style="MeetIconActive.TButton" if self._audio_bar_visible else "MeetIcon.TButton"
        )

    # ------------------- Clock & clipboard -------------------
    def _tick_clock(self) -> None:
        self._clock_job = None
        if not self._in_room:
            return
        self.lbl_clock.configure(text=time.strftime("%H:%M"))
        self._clock_job = self.after(CLOCK_INTERVAL_MS, self._tick_clock)

    def _start_clock(self) -> None:
        if self._clock_job is None and self._in_room:
            self.lbl_clock.configure(text=time.strftime("%H:%M"))
            self._clock_job = self.after(CLOCK_INTERVAL_MS, self._tick_clock)

    def _stop_clock(self) -> None:
        if self._clock_job is not None:
            try:
                self.after_cancel(self._clock_job)
            except Exception:
                pass
            self._clock_job = None

    def _copy_room_name(self) -> None:
        name = getattr(self.app, "room", None) or self._room_name
        try:
            self.clipboard_clear()
            self.clipboard_append(str(name))
        except tk.TclError:
            return
        self.btn_copy_room.configure(text="✓ Đã chép", width=9)
        if self._copy_job is not None:
            try:
                self.after_cancel(self._copy_job)
            except Exception:
                pass
        self._copy_job = self.after(1500, self._restore_copy_button)

    def _restore_copy_button(self) -> None:
        self._copy_job = None
        self.btn_copy_room.configure(text="📋", width=3)

    # ------------------- Config helpers -------------------
    def _video_endpoint(self) -> Tuple[str, int]:
        default_host = getattr(config_client, "SERVER_HOST", "127.0.0.1") if config_client else "127.0.0.1"
        host = getattr(getattr(self.app, "client", None), "host", None) or default_host
        port = getattr(config_client, "UDP_PORT_VIDEO", DEFAULT_UDP_PORT_VIDEO) if config_client else DEFAULT_UDP_PORT_VIDEO
        return str(host), int(port)

    @staticmethod
    def _media_render_available() -> bool:
        return Image is not None and ImageTk is not None

    @staticmethod
    def _media_capture_available() -> bool:
        return (
            VideoCallClient is not None
            and cv2 is not None
            and Image is not None
            and ImageTk is not None
        )

    # ------------------- Background-thread callbacks (NO Tk calls!) -------------------
    def _on_local_frame(self, frame_bgr: Any) -> None:
        """Called from VideoCallClient background TX thread. Pure data transform only."""
        if frame_bgr is None or cv2 is None:
            return
        try:
            rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        except Exception:
            return
        with self._frame_lock:
            if not self.cam_visible:
                return
            self._local_frame_rgb = rgb
            self._local_dirty = True

    def _on_remote_frame(self, user: str, jpeg_bytes: bytes) -> None:
        """Called from VideoCallClient background RX thread. Pure decode only."""
        if not user or not jpeg_bytes:
            return
        rgb: Any = None
        try:
            if cv2 is not None and np is not None:
                arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
                bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
                if bgr is None:
                    return
                rgb = cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB)
            elif Image is not None:
                with Image.open(io.BytesIO(jpeg_bytes)) as im:
                    rgb = im.convert("RGB")
            else:
                return
        except Exception:
            return

        with self._frame_lock:
            self._remote_frames[user] = rgb
            self._remote_dirty = True

    def _on_video_error(self, err: str) -> None:
        """Called from VideoCallClient background thread. Enqueues message for Tk main thread."""
        if err:
            self._error_queue.put(str(err))

    # ------------------- Tk main-thread render loop -------------------
    def _start_render_loop(self) -> None:
        if self._render_job is None and self._in_room:
            self._render_job = self.after(RENDER_INTERVAL_MS, self._render_loop)
        self._start_clock()

    def _stop_render_loop(self) -> None:
        if self._render_job is not None:
            try:
                self.after_cancel(self._render_job)
            except Exception:
                pass
            self._render_job = None

    def _set_canvas_notice(self, text: Optional[str]) -> None:
        """Small error/info banner at the top of the stage (media libs missing, video errors...)."""
        self._notice_text = text
        self.canvas.delete("notice")
        if not text:
            return
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        if w < 60 or h < 60:
            return
        txt = self.canvas.create_text(
            w // 2,
            22,
            text=text,
            fill=C_MEDIA,
            font=FONT_NOTICE,
            justify=tk.CENTER,
            width=max(100, w - 80),
            anchor=tk.N,
            tags="notice",
        )
        bbox = self.canvas.bbox(txt)
        if bbox:
            pill = draw_rounded_rect(
                self.canvas,
                bbox[0] - 12,
                bbox[1] - 6,
                bbox[2] + 12,
                bbox[3] + 6,
                radius=12,
                fill=C_BADGE,
                outline=C_TILE,
                width=1,
                tags="notice",
            )
            self.canvas.tag_lower(pill, txt)
        self.canvas.tag_raise("notice")

    @staticmethod
    def _to_pil_image(frame: Any) -> Any:
        if Image is None:
            return None
        if isinstance(frame, Image.Image):
            return frame
        return Image.fromarray(frame)

    def _sync_cam_disabled_ui(self) -> None:
        """Reset local PiP and camera button when camera stops or becomes unavailable."""
        self.cam_visible = False
        with self._frame_lock:
            self._local_frame_rgb = None
            self._local_dirty = False
        self._local_imgtk = None
        self.canvas.delete("local")
        self.btn_cam.configure(text="🎥  Bật cam", style="MeetMediaOff.TButton")
        self._stage_dirty = True

    def _render_loop(self) -> None:
        self._render_job = None
        if not self._in_room:
            return

        # Drain background video errors on main thread
        while True:
            try:
                err = self._error_queue.get_nowait()
            except queue.Empty:
                break
            if err != self._last_video_error:
                self._last_video_error = err
                logger.warning("Video client error: %s", err)
                self.append_chat(f"[Video] {err}")

        # Keep cam button & local PiP synced if vclient disabled camera asynchronously
        if (
            self.vclient is not None
            and self.cam_visible
            and not getattr(self.vclient, "cam_visible", True)
        ):
            self._sync_cam_disabled_ui()

        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        size_changed = (w, h) != self._last_canvas_size
        if size_changed:
            self._last_canvas_size = (w, h)

        with self._frame_lock:
            has_local = self.cam_visible and self._local_frame_rgb is not None
            local_dirty = self._local_dirty
            if local_dirty:
                self._local_dirty = False
            remote_dirty = self._remote_dirty
            if remote_dirty:
                self._remote_dirty = False
            remote_snapshot = dict(self._remote_frames)

        stage_dirty = self._stage_dirty
        self._stage_dirty = False
        has_remote_tiles = bool(self._remote_users(remote_snapshot))
        solo_self_video = has_local and not has_remote_tiles

        need_stage = size_changed or stage_dirty or remote_dirty or (solo_self_video and local_dirty)
        if need_stage:
            self._render_remotes_main(remote_snapshot, w, h)

        if has_remote_tiles and has_local:
            if local_dirty or need_stage:
                with self._frame_lock:
                    local_frame = self._local_frame_rgb
                if local_frame is not None:
                    self._render_local_main(local_frame, w, h)
        elif need_stage:
            self.canvas.delete("local")

        if self._in_room:
            self._render_job = self.after(RENDER_INTERVAL_MS, self._render_loop)

    # ------------------- Stage (tiles) rendering -------------------
    def _my_username(self) -> str:
        return str(getattr(self.app, "username", None) or "")

    def _remote_users(self, remote_frames: Dict[str, Any]) -> List[str]:
        me = self._my_username()
        users: List[str] = [u for u in self._participants if u != me]
        for u in remote_frames:
            if u != me and u not in users:
                users.append(u)
        return users

    def _text_width(self, text: str, font: Any) -> int:
        try:
            if self._label_font is None or self._label_font_spec != font:
                self._label_font = tkfont.Font(root=self, font=font)
                self._label_font_spec = font
            return int(self._label_font.measure(text))
        except Exception:
            return len(text) * 8

    def _draw_name_pill(self, x: int, y_bottom: int, text: str, max_x: int, tag: str,
                        font: Any = FONT_OVERLAY, outline: str = C_TILE) -> None:
        pad_x, pad_y = 10, 5
        tw = self._text_width(text, font)
        th = 16
        px1 = x
        px2 = min(max_x, x + tw + pad_x * 2)
        py2 = y_bottom
        py1 = py2 - th - pad_y * 2
        draw_rounded_rect(
            self.canvas, px1, py1, px2, py2, radius=12,
            fill=C_BADGE, outline=outline, width=1, tags=tag,
        )
        self.canvas.create_text(
            px1 + pad_x,
            (py1 + py2) // 2,
            anchor=tk.W,
            text=text,
            fill=C_TEXT,
            font=font,
            width=max(10, px2 - px1 - pad_x * 2 + 4),
            tags=tag,
        )

    def _draw_avatar_tile(self, user: str, x1: int, y1: int, x2: int, y2: int,
                          caption: Optional[str], hint: Optional[str]) -> None:
        inner_w = max(1, x2 - x1)
        inner_h = max(1, y2 - y1)
        radius = max(24, min(52, min(inner_w, inner_h) // 4))
        radius = max(6, min(radius, min(inner_w, inner_h) // 2 - 4))
        cx = (x1 + x2) // 2
        has_caption = bool(caption) and inner_h >= 2 * radius + 96
        cy = (y1 + y2) // 2 - (10 if has_caption else 0)
        self.canvas.create_oval(
            cx - radius, cy - radius, cx + radius, cy + radius,
            fill=avatar_color(user), outline="", tags="remote",
        )
        family = FONT_AVATAR[0] if FONT_AVATAR else "Segoe UI"
        self.canvas.create_text(
            cx, cy,
            text=avatar_initial(user),
            fill="#ffffff",
            font=(family, max(10, int(radius * 0.9)), "bold"),
            tags="remote",
        )
        ty = cy + radius + 18
        if has_caption:
            self.canvas.create_text(
                cx, ty, text=caption, fill=C_MUTED, font=FONT_SMALL, tags="remote",
            )
            ty += 22
        if hint and inner_h >= 2 * radius + 96 + (22 if has_caption else 0) - 30 and ty < y2 - 40:
            self.canvas.create_text(
                cx, ty, text=hint, fill=C_MUTED, font=FONT_SMALL, tags="remote",
            )

    def _draw_tile_image(self, key: str, frame: Any, x1: int, y1: int, x2: int, y2: int) -> bool:
        if frame is None or not self._media_render_available():
            return False
        inset = 3
        inner_w = max(1, x2 - x1 - inset * 2)
        inner_h = max(1, y2 - y1 - inset * 2)
        try:
            pil_img = self._to_pil_image(frame)
            if pil_img is None:
                return False
            src_w, src_h = pil_img.size
            fit_w, fit_h, off_x, off_y = compute_aspect_fit(src_w, src_h, inner_w, inner_h)
            resized = pil_img.resize((fit_w, fit_h))
            imgtk = ImageTk.PhotoImage(image=resized)
        except Exception:
            return False
        self._remote_imgtk[key] = imgtk
        self.canvas.create_image(
            x1 + inset + off_x, y1 + inset + off_y, anchor=tk.NW, image=imgtk, tags="remote",
        )
        return True

    def _render_remotes_main(self, remote_frames: Dict[str, Any], w: int, h: int) -> None:
        self.canvas.delete("remote")
        self._remote_imgtk.clear()

        if w < 20 or h < 20:
            self.canvas.tag_raise("local")
            self.canvas.tag_raise("notice")
            return

        me = self._my_username()
        remote_users = self._remote_users(remote_frames)
        # (user, frame, display_name, is_self_tile)
        tiles: List[Tuple[str, Any, str, bool]] = [
            (u, remote_frames.get(u), u, False) for u in remote_users
        ]
        solo = not tiles
        if solo:
            with self._frame_lock:
                local_frame = self._local_frame_rgb if self.cam_visible else None
            name = me or "Bạn"
            tiles = [(SELF_TILE_KEY, local_frame, f"{name} (Bạn)" if me else "Bạn", True)]

        count = len(tiles)
        cols = max(1, math.ceil(math.sqrt(count)))
        rows = max(1, math.ceil(count / cols))
        cell_w = w // cols
        cell_h = h // rows
        if cell_w <= 0 or cell_h <= 0:
            self.canvas.tag_raise("local")
            return

        gap = 6 if (cell_w > 40 and cell_h > 40) else 0
        for idx, (key, frame, label, is_self) in enumerate(tiles):
            r, c = divmod(idx, cols)
            x1 = c * cell_w + gap
            y1 = r * cell_h + gap
            x2 = (c + 1) * cell_w - gap
            y2 = (r + 1) * cell_h - gap

            draw_rounded_rect(
                self.canvas, x1, y1, x2, y2, radius=14,
                fill=C_TILE, outline=C_BORDER, width=1, tags="remote",
            )

            drawn = self._draw_tile_image(key, frame, x1, y1, x2, y2)
            avatar_name = (me or "Bạn") if is_self else key
            if not drawn:
                caption = CAM_OFF_CAPTION
                hint = WAITING_HINT_TEXT if solo else None
                self._draw_avatar_tile(avatar_name, x1, y1, x2, y2, caption, hint)
            elif solo and (y2 - y1) >= 120:
                self.canvas.create_text(
                    (x1 + x2) // 2, y1 + 22, text=WAITING_HINT_TEXT,
                    fill=C_TEXT, font=FONT_SMALL, tags="remote",
                )

            if (x2 - x1) >= 60 and (y2 - y1) >= 50:
                self._draw_name_pill(x1 + 10, y2 - 10, str(label), x2 - 8, "remote")

        self._draw_notice_overlay()
        self.canvas.tag_raise("local")
        self.canvas.tag_raise("notice")

    def _draw_notice_overlay(self) -> None:
        if self._notice_text:
            self._set_canvas_notice(self._notice_text)

    def _render_local_main(self, frame: Any, w: int, h: int) -> None:
        if not self.cam_visible or w < 20 or h < 20 or not self._media_render_available():
            return

        max_pip_w = min(208, max(1, w - 36))
        max_pip_h = min(117, max(1, h - 36))
        if max_pip_w <= 0 or max_pip_h <= 0:
            return

        try:
            pil_img = self._to_pil_image(frame)
            if pil_img is None:
                return
            src_w, src_h = pil_img.size
            fit_w, fit_h, _, _ = compute_aspect_fit(src_w, src_h, max_pip_w, max_pip_h)
            resized = pil_img.resize((fit_w, fit_h))
            self._local_imgtk = ImageTk.PhotoImage(image=resized)
        except Exception:
            return

        border_pad = 4
        x2 = w - 14
        y2 = h - 14
        x1 = x2 - fit_w - border_pad * 2
        y1 = y2 - fit_h - border_pad * 2

        self.canvas.delete("local")
        draw_rounded_rect(
            self.canvas, x1, y1, x2, y2, radius=12,
            fill=C_BG, outline=C_ACCENT, width=2, tags="local",
        )
        self.canvas.create_image(
            x1 + border_pad, y1 + border_pad, anchor=tk.NW, image=self._local_imgtk, tags="local",
        )
        self._draw_name_pill(
            x1 + 8, y2 - 8, "Bạn", x2 - 6, "local", font=FONT_TINY, outline=C_ACCENT,
        )
        self.canvas.tag_raise("local")

    # ------------------- Media lifecycle -------------------
    def start_video_receiver(self) -> bool:
        """Join UDP video room in receive-only mode (cam_enabled=False)."""
        self._in_room = True
        self._last_video_error = None
        self._stage_dirty = True
        self._start_render_loop()

        if VideoCallClient is None or not self._media_render_available():
            self._set_canvas_notice(
                "Chưa cài đặt Pillow hoặc OpenCV — chế độ video không khả dụng (chat/âm thanh vẫn hoạt động)."
            )
            return False

        self.stop_media()
        self._in_room = True
        self._start_render_loop()

        host, port = self._video_endpoint()
        room = getattr(self.app, "room", None) or "default"
        user = getattr(self.app, "username", None) or "guest"
        token = _app_token(self.app)
        media_key = _app_media_key(self.app)
        try:
            client = VideoCallClient(
                host,
                port,
                on_remote_frame=self._on_remote_frame,
                on_local_frame=self._on_local_frame,
                on_error=self._on_video_error,
            )
            start_kwargs: Dict[str, Any] = {"cam_enabled": False}
            if _supports_kwarg(client.start, "token"):
                start_kwargs["token"] = token
            if _supports_kwarg(client.start, "media_key"):
                start_kwargs["media_key"] = media_key
            client.start(room, user, **start_kwargs)
            self.vclient = client
            self.cam_visible = False
            self.btn_cam.configure(text="🎥  Bật cam", style="MeetMediaOff.TButton")
            self._set_canvas_notice(None)
            return True
        except Exception as e:
            logger.warning("Could not start video receiver: %s", e)
            self.vclient = None
            self.cam_visible = False
            self._set_canvas_notice(f"Video không khả dụng: {e}")
            return False

    def stop_media(self) -> None:
        """Stop VideoCallClient, render loop and clock safely."""
        self._stop_render_loop()
        self._stop_clock()
        vc = self.vclient
        self.vclient = None
        self.cam_visible = False
        if vc is not None:
            try:
                vc.stop()
            except Exception:
                pass

    def reset_room(self) -> None:
        """Reset all room UI state, media clients, frame buffers, chat, and controls."""
        self._in_room = False
        self.stop_media()
        if self._copy_job is not None:
            try:
                self.after_cancel(self._copy_job)
            except Exception:
                pass
            self._copy_job = None
        self.btn_copy_room.configure(text="📋", width=3)

        with self._frame_lock:
            self._remote_frames.clear()
            self._local_frame_rgb = None
            self._remote_dirty = False
            self._local_dirty = False

        while not self._error_queue.empty():
            try:
                self._error_queue.get_nowait()
            except queue.Empty:
                break
        self._last_video_error = None
        self._last_canvas_size = (0, 0)
        self._notice_text = None
        self._stage_dirty = True

        self._remote_imgtk.clear()
        self._local_imgtk = None
        self.canvas.delete("all")

        self.txt_chat.configure(state=tk.NORMAL)
        self.txt_chat.delete("1.0", tk.END)
        self.txt_chat.configure(state=tk.DISABLED)
        self.ent_chat.delete(0, tk.END)

        self.lst_users.delete(0, tk.END)
        self._participants = []
        self._room_name = "Phòng"
        self._count = 0
        self._unread_chat = 0
        self.lbl_title.configure(text=self._title_text())
        self.lbl_clock.configure(text=time.strftime("%H:%M"))

        self.btn_mic.configure(text="🎙  Bật mic", style="MeetMediaOff.TButton")
        self.btn_cam.configure(text="🎥  Bật cam", style="MeetMediaOff.TButton")

        # Entering a room opens the chat drawer by default
        self._active_panel = "chat"
        self._apply_panel()

    # ------------------- Camera toggle -------------------
    def _toggle_cam(self) -> None:
        if not getattr(self.app, "room", None):
            messagebox.showwarning("Video", "Hãy tham gia phòng trước.")
            return

        if not self._media_capture_available():
            messagebox.showwarning(
                "Video",
                "Chưa cài OpenCV hoặc Pillow để bật camera.",
            )
            return

        if self.vclient is None:
            host, port = self._video_endpoint()
            token = _app_token(self.app)
            media_key = _app_media_key(self.app)
            try:
                client = VideoCallClient(
                    host,
                    port,
                    on_remote_frame=self._on_remote_frame,
                    on_local_frame=self._on_local_frame,
                    on_error=self._on_video_error,
                )
                start_kwargs: Dict[str, Any] = {"cam_enabled": False}
                if _supports_kwarg(client.start, "token"):
                    start_kwargs["token"] = token
                if _supports_kwarg(client.start, "media_key"):
                    start_kwargs["media_key"] = media_key
                client.start(
                    self.app.room or "default",
                    self.app.username or "guest",
                    **start_kwargs,
                )
                self.vclient = client
                self._in_room = True
                self._start_render_loop()
            except Exception as e:
                messagebox.showwarning("Video", f"Không thể khởi tạo video: {e}")
                return

        want_on = not self.cam_visible
        try:
            actual = bool(self.vclient.set_cam_enabled(want_on))
        except Exception as e:
            messagebox.showwarning("Video", f"Không thể bật/tắt camera: {e}")
            actual = False

        if want_on and not actual:
            messagebox.showwarning(
                "Video",
                "Không thể mở camera (không tìm thấy webcam hoặc camera đang được ứng dụng khác sử dụng).",
            )

        self.cam_visible = actual
        self._stage_dirty = True
        if self.cam_visible:
            self.btn_cam.configure(text="🎥  Tắt cam", style="MeetMediaOn.TButton")
        else:
            self._sync_cam_disabled_ui()

    # ------------------- Mic & Audio Sliders -------------------
    def _toggle_mic(self) -> None:
        on = bool(self.app.toggle_mic())
        self.btn_mic.configure(
            text="🎙  Tắt mic" if on else "🎙  Bật mic",
            style="MeetMediaOn.TButton" if on else "MeetMediaOff.TButton",
        )

    def _on_mic_gain_slider(self, raw_val: Any) -> None:
        try:
            pct = max(50, min(400, int(round(float(raw_val)))))
        except (TypeError, ValueError):
            return
        self.lbl_mic_gain.configure(text=f"{pct}%")
        if hasattr(self.app, "set_mic_gain"):
            self.app.set_mic_gain(pct / 100.0)

    def _on_playback_volume_slider(self, raw_val: Any) -> None:
        try:
            pct = max(0, min(300, int(round(float(raw_val)))))
        except (TypeError, ValueError):
            return
        self.lbl_spk_vol.configure(text=f"{pct}%")
        if hasattr(self.app, "set_playback_volume"):
            self.app.set_playback_volume(pct / 100.0)

    # ------------------- Chat & room info -------------------
    def _title_text(self) -> str:
        name = self._room_name
        if len(name) > TITLE_MAX_CHARS:
            name = name[: TITLE_MAX_CHARS - 1] + "…"
        return f"{name}  •  {self._count} người"

    def _refresh_counts(self) -> None:
        self._count = len(self._participants)
        self.lbl_title.configure(text=self._title_text())
        self._refresh_drawer_title()
        self._refresh_dock()
        self._stage_dirty = True

    def set_room(self, name: str) -> None:
        self._room_name = str(name) if name else "Phòng"
        self.lbl_title.configure(text=self._title_text())

    def set_participants(self, users: List[str]) -> None:
        self._participants = [str(u) for u in users]
        self.lst_users.delete(0, tk.END)
        for u in self._participants:
            self.lst_users.insert(tk.END, u)
        self._refresh_counts()

    def user_joined(self, who: Optional[str]) -> None:
        if not who:
            return
        if who not in self._participants:
            self._participants.append(who)
            self.lst_users.insert(tk.END, who)
            self._refresh_counts()
        self.append_chat(f"* {who} đã tham gia vào phòng *")

    def user_left(self, who: Optional[str]) -> None:
        if not who:
            return
        self._participants = [u for u in self._participants if u != who]
        self.lst_users.delete(0, tk.END)
        for name in self._participants:
            self.lst_users.insert(tk.END, name)
        self._refresh_counts()
        self.append_chat(f"* {who} đã rời đi *")
        with self._frame_lock:
            if who in self._remote_frames:
                del self._remote_frames[who]
                self._remote_dirty = True

    def _classify_chat_line(self, line: str) -> Tuple[str, str, str]:
        """Return (kind, sender, body). kind in system/media/dm/self/peer."""
        text = line.strip()
        if text.startswith(("—", "*", "[Hệ thống]")):
            return "system", "", line
        if text.startswith(("[Video]", "[Audio]")):
            return "media", "", line
        if text.startswith("[DM]"):
            return "dm", "", line
        head, sep, body = line.partition(": ")
        if sep and head and not head.startswith("[") and len(head) <= 40:
            kind = "self" if head == self._my_username() else "peer"
            return kind, head, body
        return "peer", "", line

    def append_chat(
        self,
        line: str,
        is_incoming_chat: Optional[bool] = None,
        local_echo: bool = False,
    ) -> None:
        kind, sender, body = self._classify_chat_line(line)
        if local_echo:
            kind = "self"
            if not sender:
                sender, body = self._my_username(), line

        self.txt_chat.configure(state=tk.NORMAL)
        if sender:
            self.txt_chat.insert(tk.END, f"{sender}: ", kind)
            self.txt_chat.insert(tk.END, body + "\n")
        else:
            self.txt_chat.insert(tk.END, line + "\n", kind)
        self.txt_chat.configure(state=tk.DISABLED)
        self.txt_chat.see(tk.END)

        if is_incoming_chat is None:
            incoming = kind in ("peer", "dm")
        else:
            incoming = bool(is_incoming_chat)
        if incoming and not local_echo and self._active_panel != "chat":
            self._unread_chat += 1
            self._refresh_dock()

    def _send_chat(self) -> None:
        text = self.ent_chat.get().strip()
        if not text:
            return
        ok = self.app.send_chat(text)
        if ok is False:
            return
        if getattr(self.app, "username", None):
            self.append_chat(f"{self.app.username}: {text}", local_echo=True)
        self.ent_chat.delete(0, tk.END)
