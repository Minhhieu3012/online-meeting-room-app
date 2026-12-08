"""
LobbyView – sảnh chờ: tạo phòng, xem danh sách phòng & tham gia phòng.
- Hiển thị username ở header.
- Double-click phòng để join nhanh; Enter trong ô tạo phòng / nhập nhanh / danh sách đều hoạt động.
- Cập nhật danh sách phòng real-time từ server push kèm fallback tự động làm mới mỗi 5 giây.
- Nút Đăng xuất thực hiện logout sạch kết nối.
"""
from __future__ import annotations

import re
import tkinter as tk
from tkinter import ttk, messagebox
from typing import List, Optional

FONT_H1 = ("Segoe UI", 16, "bold")
ROOM_PAT = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")


class ValidEntry(ttk.Frame):
    def __init__(self, parent, label: str, pattern: Optional[re.Pattern] = None, placeholder: str = "") -> None:
        super().__init__(parent)
        ttk.Label(self, text=label).pack(anchor=tk.W)
        inner = ttk.Frame(self, style="Panel.TFrame")
        inner.pack(fill=tk.X, pady=4)
        self.var = tk.StringVar()
        self.entry = ttk.Entry(inner, textvariable=self.var)
        self.entry.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=8, pady=6)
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

    def __init__(self, parent, app) -> None:
        super().__init__(parent, style="TFrame")
        self.app = app
        self._visible = False
        self._refresh_job: Optional[str] = None

        hdr = ttk.Frame(self, style="TFrame")
        hdr.pack(fill=tk.X, padx=16, pady=10)
        self.lbl_title = ttk.Label(hdr, text="Sảnh chờ", font=FONT_H1)
        self.lbl_title.pack(side=tk.LEFT)
        ttk.Button(
            hdr,
            text="Đăng xuất",
            style="Danger.TButton",
            command=self.app.do_logout,
        ).pack(side=tk.RIGHT)

        body = ttk.Frame(self, style="TFrame")
        body.pack(fill=tk.BOTH, expand=True, padx=16, pady=10)

        # Create room
        create = ttk.Labelframe(body, text="Tạo phòng mới", style="Card.TLabelframe", padding=16)
        create.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 8))
        self.ent_room = ValidEntry(create, "Tên phòng", pattern=ROOM_PAT)
        self.ent_room.pack(fill=tk.X)
        self.ent_room.entry.bind("<Return>", lambda e: self._create())
        ttk.Button(
            create,
            text="Tạo phòng",
            style="Primary.TButton",
            command=self._create,
        ).pack(anchor=tk.E, pady=(12, 0))

        # Join room
        join = ttk.Labelframe(body, text="Phòng có sẵn", style="Card.TLabelframe", padding=16)
        join.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(8, 0))

        self.lst_rooms = tk.Listbox(
            join,
            height=14,
            bg="#0f172a",
            fg="#e5e7eb",
            highlightthickness=0,
            selectbackground="#271ec3",
        )
        self.lst_rooms.pack(fill=tk.BOTH, expand=True)
        self.lst_rooms.bind("<Double-1>", lambda e: self._join_sel())
        self.lst_rooms.bind("<Return>", lambda e: self._join_sel())

        quick = ttk.Frame(join, style="Panel.TFrame")
        quick.pack(fill=tk.X, pady=(10, 0))
        ttk.Label(quick, text="Nhập tên phòng để vào nhanh:").pack(anchor=tk.W)
        self.ent_quick = ttk.Entry(quick)
        self.ent_quick.pack(fill=tk.X, pady=(4, 0))
        self.ent_quick.bind("<Return>", lambda e: self._join_action())

        row = ttk.Frame(join, style="Panel.TFrame")
        row.pack(fill=tk.X, pady=(10, 0))
        ttk.Button(
            row,
            text="Làm mới danh sách phòng",
            command=self.app.refresh_rooms,
        ).pack(side=tk.LEFT)
        ttk.Button(
            row,
            text="Vào phòng",
            style="Primary.TButton",
            command=self._join_action,
        ).pack(side=tk.RIGHT)

    # lifecycle
    def on_show(self) -> None:
        self._visible = True
        u = getattr(self.app, "username", None) or "—"
        self.lbl_title.configure(text=f"Sảnh chờ – {u}")
        self.app.refresh_rooms()
        self._schedule_refresh()

    def on_hide(self) -> None:
        self._visible = False
        self._cancel_refresh()

    def _cancel_refresh(self) -> None:
        if self._refresh_job is not None:
            try:
                self.after_cancel(self._refresh_job)
            except Exception:
                pass
            self._refresh_job = None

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

    # callbacks from app
    def populate_rooms(self, rooms: List[dict]) -> None:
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

    # actions
    def _create(self) -> None:
        if not self.ent_room.valid():
            messagebox.showwarning(
                "Phòng",
                "Tên phòng chỉ gồm chữ, số, '_', '-', '.' và tối đa 32 ký tự",
            )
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
                messagebox.showwarning(
                    "Phòng",
                    "Tên phòng chỉ gồm chữ, số, '_', '-', '.' và tối đa 32 ký tự",
                )
                return
            self.ent_quick.delete(0, tk.END)
            self.app.join_room(name)
            return
        self._join_sel()
