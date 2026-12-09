"""
LobbyView – trang chủ kiểu Google Meet (meet.google.com): tạo phòng, nhập mã tham gia nhanh
và xem danh sách phòng đang hoạt động.
- Header: logo + "HPH Meet", đồng hồ/ngày trực tiếp, avatar + username, nút Đăng xuất.
- Double-click phòng để join nhanh; Enter trong ô tạo phòng / nhập nhanh / danh sách đều hoạt động.
- Cập nhật danh sách phòng real-time từ server push kèm fallback tự động làm mới mỗi 5 giây.
- Mọi timer (làm mới + đồng hồ) được hủy sạch trong on_hide().
"""
from __future__ import annotations

import os
import re
import sys
import time
import tkinter as tk
from tkinter import ttk, messagebox
import tkinter.font as tkfont
from typing import List, Optional

try:
    from client.theme import (
        MEET_PALETTE as P,
        FONT_HERO,
        FONT_BASE,
        FONT_SMALL,
        FONT_TINY,
        avatar_color,
        avatar_initial,
    )
except ImportError:  # chạy trực tiếp từ thư mục client/
    from theme import (  # type: ignore
        MEET_PALETTE as P,
        FONT_HERO,
        FONT_BASE,
        FONT_SMALL,
        FONT_TINY,
        avatar_color,
        avatar_initial,
    )

ROOM_PAT = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
def _resolve_assets_dir() -> str:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        cand = os.path.join(meipass, "client", "assets")
        if os.path.isdir(cand):
            return cand
    return os.path.join(os.path.dirname(__file__), "assets")


ASSETS_DIR = _resolve_assets_dir()
LOGO_SIZE = 30
AVATAR_SIZE = 32
FONT_ENTRY = ("Segoe UI", 11)
ROOM_HELP = "Tên phòng chỉ gồm chữ, số, '_', '-', '.' và tối đa 32 ký tự"
EMPTY_HINT = "Chưa có phòng nào đang hoạt động. Hãy tạo cuộc họp mới!"


class ValidEntry(ttk.Frame):
    """Ô nhập có kiểm tra hợp lệ theo regex (giữ API value/clear/valid/entry/var)."""

    def __init__(self, parent, label: str = "", pattern: Optional[re.Pattern] = None,
                 placeholder: str = "") -> None:
        super().__init__(parent, style="TFrame")
        if label:
            ttk.Label(self, text=label, style="Muted.TLabel").pack(anchor=tk.W)
        self.var = tk.StringVar()
        self.entry = ttk.Entry(self, textvariable=self.var, font=FONT_ENTRY, width=10)
        self.entry.pack(fill=tk.X, pady=(4 if label else 0, 0))
        self.pattern = pattern
        if placeholder:
            self.entry.insert(0, placeholder)

    def value(self) -> str:
        return self.var.get().strip()

    def clear(self) -> None:
        self.var.set("")

    def valid(self) -> bool:
        v = self.value()
        if not v:
            return False
        if self.pattern is None:
            return True
        return bool(self.pattern.fullmatch(v))


class LobbyView(ttk.Frame):
    AUTO_REFRESH_MS = 5000
    CLOCK_MS = 1000

    def __init__(self, parent, app) -> None:
        super().__init__(parent, style="TFrame")
        self.app = app
        self._visible = False
        self._refresh_job: Optional[str] = None
        self._clock_job: Optional[str] = None
        self._logo_img = None
        self._username = ""

        self._build_header()
        ttk.Frame(self, style="Border.TFrame", height=1).pack(fill=tk.X)
        self._build_body()

    # ------------------------------------------------------------------ UI
    def _build_header(self) -> None:
        hdr = ttk.Frame(self, style="TFrame")
        hdr.pack(fill=tk.X, padx=20, pady=14)

        left = ttk.Frame(hdr, style="TFrame")
        left.pack(side=tk.LEFT)
        logo = self._load_logo()
        if logo is not None:
            lbl = ttk.Label(left, image=logo)
            lbl.image = logo
            lbl.pack(side=tk.LEFT, padx=(0, 10))
        ttk.Label(left, text="HPH Meet", style="Brand.TLabel").pack(side=tk.LEFT)

        right = ttk.Frame(hdr, style="TFrame")
        right.pack(side=tk.RIGHT)
        self.lbl_clock = ttk.Label(right, text=self._clock_text(), style="Muted.TLabel",
                                   font=FONT_BASE)
        self.lbl_clock.pack(side=tk.LEFT, padx=(0, 18))

        self.avatar = tk.Canvas(right, width=AVATAR_SIZE, height=AVATAR_SIZE, bg=P["bg"],
                                bd=0, highlightthickness=0)
        self.avatar.pack(side=tk.LEFT, padx=(0, 8))
        self.lbl_title = ttk.Label(right, text="—", style="TLabel", font=FONT_BASE)
        self.lbl_title.pack(side=tk.LEFT, padx=(0, 16))
        self._draw_avatar("")

        ttk.Button(
            right,
            text="Đăng xuất",
            style="MeetSecondary.TButton",
            command=self.app.do_logout,
        ).pack(side=tk.LEFT)

    def _build_body(self) -> None:
        body = ttk.Frame(self, style="TFrame")
        body.pack(fill=tk.BOTH, expand=True, padx=40, pady=24)
        body.columnconfigure(0, weight=52)
        body.columnconfigure(1, weight=48)
        body.rowconfigure(0, weight=1)

        # ---------------- Left: hero ----------------
        left = ttk.Frame(body, style="TFrame")
        left.grid(row=0, column=0, sticky="nsew", padx=(0, 24))
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)
        left.rowconfigure(2, weight=1)
        hero = ttk.Frame(left, style="TFrame")
        hero.grid(row=1, column=0, sticky="ew")

        self.lbl_hero = ttk.Label(
            hero,
            text="Cuộc họp video chất lượng\ncao cho mọi người",
            style="Hero.TLabel",
            font=FONT_HERO,
            justify=tk.LEFT,
        )
        self.lbl_hero.pack(anchor=tk.W)
        self.lbl_sub = ttk.Label(
            hero,
            text=("Tạo phòng họp mới tức thì hoặc nhập tên phòng để tham gia ngay — "
                  "mã hóa AES-256-GCM và truyền hình ảnh/âm thanh độ trễ thấp."),
            style="Muted.TLabel",
            font=FONT_BASE,
            wraplength=420,
            justify=tk.LEFT,
        )
        self.lbl_sub.pack(anchor=tk.W, pady=(12, 22))
        left.bind("<Configure>", self._on_left_configure)

        create = ttk.Frame(hero, style="TFrame")
        create.pack(fill=tk.X)
        self.ent_room = ValidEntry(create, pattern=ROOM_PAT)
        self.ent_room.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self.ent_room.entry.bind("<Return>", lambda e: self._create())
        self.btn_create = ttk.Button(
            create,
            text="＋ Cuộc họp mới",
            style="MeetPrimary.TButton",
            command=self._create,
        )
        self.btn_create.pack(side=tk.LEFT)
        ttk.Label(hero, text="Đặt tên phòng (chữ, số, '_', '-', '.') rồi tạo cuộc họp mới",
                  style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 0))

        ttk.Frame(hero, style="Border.TFrame", height=1).pack(fill=tk.X, pady=22)

        quick = ttk.Frame(hero, style="TFrame")
        quick.pack(fill=tk.X)
        self.ent_quick = ttk.Entry(quick, font=FONT_ENTRY, width=10)
        self.ent_quick.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 10))
        self.ent_quick.bind("<Return>", lambda e: self._join_action())
        ttk.Button(
            quick,
            text="Tham gia",
            style="MeetSecondary.TButton",
            command=self._join_action,
        ).pack(side=tk.LEFT)
        ttk.Label(hero, text="Nhập tên phòng để tham gia nhanh",
                  style="Muted.TLabel").pack(anchor=tk.W, pady=(6, 0))

        # ---------------- Right: active rooms card ----------------
        border = ttk.Frame(body, style="Border.TFrame", padding=1)
        border.grid(row=0, column=1, sticky="nsew", padx=(24, 0))
        card = ttk.Frame(border, style="Surface.TFrame", padding=20)
        card.pack(fill=tk.BOTH, expand=True)

        head = ttk.Frame(card, style="Surface.TFrame")
        head.pack(fill=tk.X, pady=(0, 12))
        ttk.Label(head, text="Phòng đang hoạt động", style="SurfaceHeading.TLabel").pack(side=tk.LEFT)
        ttk.Button(
            head,
            text="↻ Làm mới",
            style="MeetGhost.TButton",
            command=self.app.refresh_rooms,
        ).pack(side=tk.RIGHT)
        self.lbl_count = tk.Label(
            head, text="0 phòng", bg=P["accent_bg"], fg=P["accent"],
            font=FONT_TINY, padx=10, pady=2, bd=0,
        )
        self.lbl_count.pack(side=tk.LEFT, padx=(10, 0))

        listwrap = ttk.Frame(card, style="Surface.TFrame")
        listwrap.pack(fill=tk.BOTH, expand=True)
        self.lst_rooms = tk.Listbox(
            listwrap,
            height=10,
            width=10,
            bg=P["bg"],
            fg=P["text"],
            selectbackground=P["accent_bg"],
            selectforeground=P["accent"],
            font=("Segoe UI", 11),
            activestyle="none",
            relief=tk.FLAT,
            bd=0,
            highlightthickness=1,
            highlightbackground=P["tile"],
            highlightcolor=P["accent"],
            exportselection=False,
        )
        self.lst_rooms.pack(fill=tk.BOTH, expand=True)
        self.lst_rooms.bind("<Double-1>", lambda e: self._join_sel())
        self.lst_rooms.bind("<Return>", lambda e: self._join_sel())

        self.lbl_empty = ttk.Label(
            self.lst_rooms, text=EMPTY_HINT, style="Muted.TLabel", font=FONT_BASE,
            wraplength=260, justify=tk.CENTER, anchor=tk.CENTER,
        )
        self.lbl_empty.place(relx=0.5, rely=0.5, anchor=tk.CENTER)

        foot = ttk.Frame(card, style="Surface.TFrame")
        foot.pack(fill=tk.X, pady=(14, 0))
        ttk.Label(foot, text="Nhấp đúp vào phòng để vào nhanh",
                  style="SurfaceMuted.TLabel").pack(side=tk.LEFT)
        ttk.Button(
            foot,
            text="Vào phòng",
            style="MeetPrimary.TButton",
            command=self._join_action,
        ).pack(side=tk.RIGHT)

    def _fit_hero_font(self, width: int):
        """Chọn cỡ chữ lớn nhất (≤ FONT_HERO) mà dòng dài nhất của headline vừa cột trái."""
        longest = "Cuộc họp video chất lượng"
        fam, base = FONT_HERO[0], int(FONT_HERO[1])
        extra = tuple(FONT_HERO[2:])
        for size in range(base, 13, -1):
            f = (fam, size) + extra
            try:
                if tkfont.Font(root=self, font=f).measure(longest) <= width - 4:
                    return f
            except tk.TclError:
                break
        return (fam, 14) + extra

    def _on_left_configure(self, event) -> None:
        try:
            w = int(event.width)
            self.lbl_sub.configure(wraplength=max(260, w - 16))
            # Co chữ headline khi cột trái hẹp (960x600) để không bị cắt
            self.lbl_hero.configure(font=self._fit_hero_font(w))
        except tk.TclError:
            pass

    # ------------------------------------------------------------- helpers
    def _load_logo(self):
        p = os.path.join(ASSETS_DIR, "hph_logo.png")
        if not os.path.exists(p):
            return None
        try:
            try:
                from PIL import Image, ImageTk  # pip install pillow

                im = Image.open(p).convert("RGBA").resize((LOGO_SIZE, LOGO_SIZE), Image.LANCZOS)
                self._logo_img = ImageTk.PhotoImage(im)
            except Exception:
                img = tk.PhotoImage(file=p)
                w, h = img.width(), img.height()
                if max(w, h) > LOGO_SIZE:
                    step = max(1, int(round(max(w, h) / float(LOGO_SIZE))))
                    img = img.subsample(step, step)
                self._logo_img = img
            return self._logo_img
        except Exception:
            return None

    def _draw_avatar(self, name: str) -> None:
        c = self.avatar
        c.delete("all")
        c.create_oval(1, 1, AVATAR_SIZE - 1, AVATAR_SIZE - 1, fill=avatar_color(name), outline="")
        c.create_text(AVATAR_SIZE // 2, AVATAR_SIZE // 2, text=avatar_initial(name),
                      fill="#ffffff", font=("Segoe UI", 12, "bold"))

    @staticmethod
    def _clock_text() -> str:
        return time.strftime("%H:%M • %d/%m/%Y")

    # ----------------------------------------------------------- lifecycle
    def on_show(self) -> None:
        self._visible = True
        u = getattr(self.app, "username", None) or ""
        self._username = u
        self.lbl_title.configure(text=u or "—")
        self._draw_avatar(u)
        self._tick_clock()
        self.app.refresh_rooms()
        self._schedule_refresh()

    def on_hide(self) -> None:
        self._visible = False
        self._cancel_refresh()
        self._cancel_clock()

    def _cancel_refresh(self) -> None:
        if self._refresh_job is not None:
            try:
                self.after_cancel(self._refresh_job)
            except Exception:
                pass
            self._refresh_job = None

    def _cancel_clock(self) -> None:
        if self._clock_job is not None:
            try:
                self.after_cancel(self._clock_job)
            except Exception:
                pass
            self._clock_job = None

    def _schedule_refresh(self) -> None:
        self._cancel_refresh()
        if self._visible:
            self._refresh_job = self.after(self.AUTO_REFRESH_MS, self._auto_refresh)

    def _auto_refresh(self) -> None:
        self._refresh_job = None
        if not self._visible:
            return
        self.app.refresh_rooms()
        self._schedule_refresh()

    def _tick_clock(self) -> None:
        self._cancel_clock()
        if not self._visible:
            return
        try:
            self.lbl_clock.configure(text=self._clock_text())
        except tk.TclError:
            return
        self._clock_job = self.after(self.CLOCK_MS, self._tick_clock)

    # --------------------------------------------------- callbacks from app
    def populate_rooms(self, rooms: List[dict]) -> None:
        rooms = rooms or []
        # Giữ lại phòng đang được chọn nếu vẫn tồn tại sau khi làm mới
        selected_name: Optional[str] = None
        sel = self.lst_rooms.curselection()
        if sel:
            try:
                selected_name = self.lst_rooms.get(sel[0]).split("  [")[0]
            except Exception:
                selected_name = None

        self.lst_rooms.delete(0, tk.END)
        reselect_idx: Optional[int] = None
        for idx, r in enumerate(rooms):
            r_name = r.get("name", "")
            r_users = r.get("users", 0)
            self.lst_rooms.insert(tk.END, f"{r_name}  [{r_users}]")
            if selected_name is not None and r_name == selected_name:
                reselect_idx = idx
        if reselect_idx is not None:
            self.lst_rooms.selection_set(reselect_idx)

        self.lbl_count.configure(text=f"{len(rooms)} phòng")
        if rooms:
            self.lbl_empty.place_forget()
        else:
            self.lbl_empty.place(relx=0.5, rely=0.5, anchor=tk.CENTER)

    # -------------------------------------------------------------- actions
    def _create(self) -> None:
        if not self.ent_room.valid():
            messagebox.showwarning("Phòng", ROOM_HELP)
            return
        name = self.ent_room.value()
        self.ent_room.clear()
        self.app.create_room(name)

    def _join_sel(self) -> None:
        sel = self.lst_rooms.curselection()
        if not sel:
            return
        name = self.lst_rooms.get(sel[0]).split("  [")[0]
        self.app.join_room(name)

    def _join_action(self) -> None:
        # Ưu tiên theo ô nhập nhanh; nếu trống thì dùng lựa chọn danh sách
        name = self.ent_quick.get().strip()
        if name:
            if not ROOM_PAT.fullmatch(name):
                messagebox.showwarning("Phòng", ROOM_HELP)
                return
            self.ent_quick.delete(0, tk.END)
            self.app.join_room(name)
            return
        self._join_sel()

