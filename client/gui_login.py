"""
LoginView – màn hình đăng nhập kiểu Google Meet (dark) cho HPH Meet.
- Thẻ (card) nổi giữa màn hình, viền mảnh 1px, logo + "HPH Meet".
- Server IP/Host: mặc định theo client.config.SERVER_HOST (127.0.0.1), cho phép nhập IP LAN/VPN.
- Username: chỉ chữ/số/._- (3–20 ký tự), không khoảng trắng.
- Email: đúng định dạng; tự chuyển về chữ thường.
- Nút tiếp tục tự khóa/mở theo trạng thái hợp lệ; Enter để submit từ bất kỳ ô nào.
- Tải logo HPH nếu có client/assets/hph_logo.png (Pillow tùy chọn, có fallback PhotoImage).
"""
from __future__ import annotations

import os
import re
import sys
import tkinter as tk
from tkinter import ttk
from typing import Callable, Optional

try:
    from client import config as config_client
    DEFAULT_SERVER_HOST = getattr(config_client, "SERVER_HOST", "127.0.0.1") or "127.0.0.1"
except Exception:  # pragma: no cover - cấu hình lỗi thì dùng mặc định
    config_client = None
    DEFAULT_SERVER_HOST = "127.0.0.1"

try:
    from client.theme import FONT_BASE
    from client.theme import MEET_PALETTE as P
except ImportError:  # chạy trực tiếp từ thư mục client/
    from theme import FONT_BASE
    from theme import MEET_PALETTE as P  # type: ignore

PALETTE = {
    "muted": P["muted"],
    "success": P["success"],
    "danger": P["danger"],
}

def _resolve_assets_dir() -> str:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = os.path.join(meipass, "client", "assets")
        if os.path.isdir(cand):
            return cand
    return os.path.join(os.path.dirname(__file__), "assets")


ASSETS_DIR = _resolve_assets_dir()
CARD_WIDTH = 440
LOGO_SIZE = 46


class ValidEntry(ttk.Frame):
    """Entry có kiểm tra hợp lệ realtime + icon trạng thái + callback khi hợp lệ thay đổi."""

    def __init__(
        self,
        parent,
        label: str,
        pattern: Optional[re.Pattern] = None,
        placeholder: str = "",
        help_text: str = "",
        on_valid_change: Optional[Callable[[bool], None]] = None,
    ) -> None:
        super().__init__(parent, style="Surface.TFrame")
        self.pattern = pattern
        self.on_valid_change = on_valid_change

        ttk.Label(self, text=label, style="Surface.TLabel", font=FONT_BASE).pack(anchor=tk.W)

        row = ttk.Frame(self, style="Surface.TFrame")
        row.pack(fill=tk.X, pady=(4, 0))
        self.var = tk.StringVar()
        self.entry = ttk.Entry(row, textvariable=self.var, font=("Segoe UI", 11))
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.status = ttk.Label(
            row, text="•", width=2, anchor=tk.CENTER,
            style="Surface.TLabel", foreground=PALETTE["muted"],
            font=("Segoe UI", 12, "bold"),
        )
        self.status.pack(side=tk.RIGHT, padx=(8, 0))

        if help_text:
            ttk.Label(self, text=help_text, style="SurfaceMuted.TLabel").pack(anchor=tk.W, pady=(3, 0))

        self.var.trace_add("write", lambda *_: self._recheck())
        if placeholder:
            self.var.set(placeholder)

    def value(self) -> str:
        return self.var.get().strip()

    def _recheck(self) -> None:
        val = self.value()
        if not val:
            self.status.configure(text="•", foreground=PALETTE["muted"])  # idle
            if self.on_valid_change:
                self.on_valid_change(False)
            return
        ok = True
        if self.pattern is not None:
            ok = bool(self.pattern.fullmatch(val))
        self.status.configure(
            text="✔" if ok else "✖",
            foreground=PALETTE["success"] if ok else PALETTE["danger"],
        )
        if self.on_valid_change:
            self.on_valid_change(ok)

    def valid(self) -> bool:
        val = self.value()
        return bool(val and (self.pattern.fullmatch(val) if self.pattern else True))


class LoginView(ttk.Frame):
    HOST_PAT = re.compile(r"^[A-Za-z0-9.:_-]{1,64}$")
    USER_PAT = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")
    EMAIL_PAT = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")

    def __init__(self, parent, app) -> None:
        super().__init__(parent, style="TFrame")
        self.app = app
        self._logo_img = None

        wrap = ttk.Frame(self, style="TFrame")
        wrap.pack(expand=True)

        # Viền 1px quanh thẻ: Border.TFrame (padding=1) -> Surface.TFrame
        border = ttk.Frame(wrap, style="Border.TFrame", padding=1)
        border.pack()
        card = ttk.Frame(border, style="Surface.TFrame", padding=32, width=CARD_WIDTH)
        card.pack()
        # Strut: ép chiều rộng nội dung thẻ ≈ CARD_WIDTH (trừ padding 2x32)
        tk.Frame(card, width=CARD_WIDTH - 64, height=1, bg=P["surface"], bd=0,
                 highlightthickness=0).pack()

        # --- Brand header ---
        top = ttk.Frame(card, style="Surface.TFrame")
        top.pack(fill=tk.X)

        logo = self._load_logo()
        if logo is not None:
            lbl = ttk.Label(top, image=logo, style="Surface.TLabel")
            lbl.image = logo
            lbl.pack(side=tk.LEFT, padx=(0, 14))
        ttk.Label(
            top, text="HPH Meet", style="Brand.TLabel", background=P["surface"],
        ).pack(side=tk.LEFT)

        ttk.Label(
            card,
            text="Họp video & trò chuyện an toàn theo thời gian thực",
            style="SurfaceMuted.TLabel",
            wraplength=CARD_WIDTH - 20,
            justify=tk.LEFT,
        ).pack(anchor=tk.W, pady=(8, 16))

        self.btn_ok = ttk.Button(
            card,
            text="Tiếp tục vào HPH Meet",
            style="MeetPrimary.TButton",
            command=self._submit,
        )

        # --- Entries ---
        default_host = DEFAULT_SERVER_HOST
        if config_client is not None:
            default_host = getattr(config_client, "SERVER_HOST", DEFAULT_SERVER_HOST) or DEFAULT_SERVER_HOST

        self.ent_host = ValidEntry(
            card,
            "Server IP / Host",
            pattern=self.HOST_PAT,
            placeholder=default_host,
            help_text="Mặc định 127.0.0.1 (nhập IP LAN/VPN khi kết nối máy khác)",
            on_valid_change=self._sync_btn,
        )
        self.ent_host.pack(fill=tk.X)

        self.ent_user = ValidEntry(
            card,
            "Tên đăng nhập",
            pattern=self.USER_PAT,
            help_text="3–20 ký tự: chữ, số, '_', '-', '.'",
            on_valid_change=self._sync_btn,
        )
        self.ent_user.pack(fill=tk.X, pady=(10, 0))

        self.ent_mail = ValidEntry(
            card,
            "Địa chỉ email",
            pattern=self.EMAIL_PAT,
            help_text="Ví dụ: ten@congty.com",
            on_valid_change=self._sync_btn,
        )
        self.ent_mail.pack(fill=tk.X, pady=(10, 0))

        self.btn_ok.pack(fill=tk.X, pady=(18, 4))
        self.btn_ok.state(["disabled"])  # disabled by default

        self.status = ttk.Label(
            card, text=" ", style="SurfaceMuted.TLabel",
            wraplength=CARD_WIDTH - 20, justify=tk.LEFT,
        )
        self.status.pack(anchor=tk.W)

        # Bindings: Enter submit từ bất kỳ ô nào
        for ent in (self.ent_host, self.ent_user, self.ent_mail):
            ent.entry.bind("<Return>", lambda e: self._submit())
        self._sync_btn()
        self.after(50, self._focus_user)

    # --- lifecycle ---
    def on_show(self) -> None:
        self.set_status(" ", ok=None)
        self._sync_btn()
        self.after(50, self._focus_user)

    def _focus_user(self) -> None:
        try:
            self.ent_user.entry.focus_set()
        except tk.TclError:
            pass

    # --- helpers ---
    def _load_logo(self):
        paths = (
            os.path.join(ASSETS_DIR, "hph_logo.png"),
            os.path.join(os.path.dirname(__file__), "hph_logo.png"),
        )
        for p in paths:
            if not os.path.exists(p):
                continue
            try:
                # Ưu tiên Pillow để resize mượt
                try:
                    from PIL import Image, ImageTk  # pip install pillow

                    im = Image.open(p).convert("RGBA")
                    im = im.resize((LOGO_SIZE, LOGO_SIZE), Image.LANCZOS)
                    self._logo_img = ImageTk.PhotoImage(im)
                    return self._logo_img
                except Exception:
                    # Fallback không cần Pillow: dùng subsample của PhotoImage
                    img = tk.PhotoImage(file=p)
                    w, h = img.width(), img.height()
                    if max(w, h) > LOGO_SIZE:
                        step = max(1, int(round(max(w, h) / float(LOGO_SIZE))))
                        img = img.subsample(step, step)
                    self._logo_img = img
                    return img
            except Exception:
                pass
        return None

    def _sync_btn(self, *_) -> None:
        if not (
            hasattr(self, "ent_host")
            and hasattr(self, "ent_user")
            and hasattr(self, "ent_mail")
            and hasattr(self, "btn_ok")
        ):
            return
        if self.ent_host.valid() and self.ent_user.valid() and self.ent_mail.valid():
            self.btn_ok.state(["!disabled"])
        else:
            self.btn_ok.state(["disabled"])

    def _submit(self) -> None:
        if not (self.ent_host.valid() and self.ent_user.valid() and self.ent_mail.valid()):
            self.set_status("Vui lòng nhập đúng Server IP, tên đăng nhập và email.", ok=False)
            self._sync_btn()
            return
        server_host = self.ent_host.value()
        email = self.ent_mail.value().lower()
        self.app.do_login(self.ent_user.value(), email, server_host)

    def set_status(self, text: str, ok: Optional[bool]) -> None:
        color = PALETTE["muted"] if ok is None else (PALETTE["success"] if ok else PALETTE["danger"])
        self.status.configure(text=text, foreground=color)
