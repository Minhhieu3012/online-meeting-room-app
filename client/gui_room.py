"""
RoomView – giao diện phòng họp: danh sách người tham gia, video grid/PiP, điều khiển mic/cam, chat.
- Soft-import Pillow (PIL), OpenCV (cv2), NumPy và VideoCallClient để app không crash khi thiếu thư viện media.
- Thread-safe hoàn toàn với Tkinter: các callback từ luồng nền chỉ decode & lưu buffer dưới Lock;
  mọi thao tác ImageTk/Canvas chạy trên Tk main thread qua vòng lặp self.after(33, ...).
- Sử dụng đúng cổng UDP video: config_client.UDP_PORT_VIDEO (10000).
"""
from __future__ import annotations

import io
import logging
import math
import queue
import threading
import tkinter as tk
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
    from advanced_feature.video_call import VideoCallClient
except Exception:
    VideoCallClient = None  # type: ignore[assignment]

try:
    from advanced_feature import config_client
except Exception:
    config_client = None  # type: ignore[assignment]

logger = logging.getLogger("HPH-RoomView")

FONT_H1 = ("Segoe UI", 16, "bold")
FONT_OVERLAY = ("Segoe UI", 10, "bold")
FONT_PIP_BADGE = ("Segoe UI", 8, "bold")
FONT_NOTICE = ("Segoe UI", 11)
DEFAULT_UDP_PORT_VIDEO = 10000
RENDER_INTERVAL_MS = 33
DEFAULT_MIC_GAIN_PCT = 180
DEFAULT_SPK_VOL_PCT = 150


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

        # Header
        self.hdr = ttk.Frame(self, style="TFrame")
        self.hdr.pack(fill=tk.X, padx=16, pady=10)
        self.lbl_title = ttk.Label(self.hdr, text=self._title_text(), font=FONT_H1)
        self.lbl_title.pack(side=tk.LEFT)
        ttk.Button(
            self.hdr,
            text="Rời phòng",
            style="Danger.TButton",
            command=self.app.leave_room,
        ).pack(side=tk.RIGHT)

        # Body (responsive 3-column grid so 960x600 fits video + sliders + chat cleanly)
        body = ttk.Frame(self, style="TFrame")
        body.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 10))
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=0)
        body.grid_columnconfigure(1, weight=3, minsize=460)
        body.grid_columnconfigure(2, weight=1, minsize=220)

        # Participants
        left = ttk.Labelframe(body, text="Người tham gia", style="Card.TLabelframe", padding=8)
        left.grid(row=0, column=0, sticky="ns")
        self.lst_users = tk.Listbox(
            left,
            height=18,
            width=20,
            bg="#0f172a",
            fg="#e5e7eb",
            highlightthickness=0,
            selectbackground="#6c63ff",
        )
        self.lst_users.pack(fill=tk.Y, expand=True)

        # Center: video area + media controls
        center = ttk.Frame(body, style="TFrame")
        center.grid(row=0, column=1, sticky="nsew", padx=10)
        self.canvas = tk.Canvas(center, bg="#0b1220", highlightthickness=0)
        self.canvas.pack(fill=tk.BOTH, expand=True)

        ctrls = ttk.Frame(center, style="Panel.TFrame", padding=(8, 6))
        ctrls.pack(fill=tk.X, pady=(8, 0))
        ctrls.grid_columnconfigure(3, weight=1, minsize=56)
        ctrls.grid_columnconfigure(6, weight=1, minsize=56)

        self.btn_mic = ttk.Button(ctrls, text="🎙  Bật mic", command=self._toggle_mic)
        self.btn_cam = ttk.Button(ctrls, text="🎥  Bật cam", command=self._toggle_cam)
        self.btn_mic.grid(row=0, column=0, padx=(0, 4))
        self.btn_cam.grid(row=0, column=1, padx=(0, 8))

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

        self.lbl_mic_caption = ttk.Label(ctrls, text="🎙 Mic:", style="Panel.TLabel")
        self.lbl_mic_caption.grid(row=0, column=2, padx=(0, 4))
        self.scale_mic = ttk.Scale(
            ctrls,
            from_=50,
            to=400,
            orient=tk.HORIZONTAL,
            length=68,
            variable=self.mic_gain_var,
        )
        self.scale_mic.grid(row=0, column=3, sticky="ew")
        self.lbl_mic_gain = ttk.Label(
            ctrls,
            text=f"{init_mic_pct}%",
            width=4,
            anchor=tk.E,
            style="PanelValue.TLabel",
        )
        self.lbl_mic_gain.grid(row=0, column=4, padx=(3, 8))

        self.lbl_spk_caption = ttk.Label(ctrls, text="🔊 Loa:", style="Panel.TLabel")
        self.lbl_spk_caption.grid(row=0, column=5, padx=(0, 4))
        self.scale_spk = ttk.Scale(
            ctrls,
            from_=0,
            to=300,
            orient=tk.HORIZONTAL,
            length=68,
            variable=self.spk_vol_var,
        )
        self.scale_spk.grid(row=0, column=6, sticky="ew")
        self.lbl_spk_vol = ttk.Label(
            ctrls,
            text=f"{init_spk_pct}%",
            width=4,
            anchor=tk.E,
            style="PanelValue.TLabel",
        )
        self.lbl_spk_vol.grid(row=0, column=7, padx=(3, 0))

        self.scale_mic.configure(command=self._on_mic_gain_slider)
        self.scale_spk.configure(command=self._on_playback_volume_slider)

        # Chat
        right = ttk.Labelframe(body, text="Tin nhắn", style="Card.TLabelframe", padding=8)
        right.grid(row=0, column=2, sticky="nsew")
        self.txt_chat = tk.Text(
            right,
            height=18,
            width=26,
            bg="#0f172a",
            fg="#e5e7eb",
            insertbackground="#e5e7eb",
            wrap=tk.WORD,
        )
        self.txt_chat.pack(fill=tk.BOTH, expand=True)
        self.txt_chat.configure(state=tk.DISABLED)

        row = ttk.Frame(right, style="Panel.TFrame")
        row.pack(fill=tk.X, pady=(6, 0))
        self.ent_chat = ttk.Entry(row, width=14)
        self.ent_chat.pack(side=tk.LEFT, fill=tk.X, expand=True)
        self.ent_chat.bind("<Return>", lambda e: self._send_chat())
        ttk.Button(
            row,
            text="Gửi",
            style="Primary.TButton",
            command=self._send_chat,
        ).pack(side=tk.LEFT, padx=(6, 0))

        # Video & thread-safe render state
        self.vclient: Optional[Any] = None
        self.cam_visible: bool = False
        self._in_room: bool = False
        self._render_job: Optional[str] = None
        self._last_canvas_size: Tuple[int, int] = (0, 0)
        self._notice_text: Optional[str] = None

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

    def _stop_render_loop(self) -> None:
        if self._render_job is not None:
            try:
                self.after_cancel(self._render_job)
            except Exception:
                pass
            self._render_job = None

    def _set_canvas_notice(self, text: Optional[str]) -> None:
        self._notice_text = text
        self.canvas.delete("notice")
        if not text:
            return
        w, h = self.canvas.winfo_width(), self.canvas.winfo_height()
        if w < 20 or h < 20:
            return
        self.canvas.create_text(
            w // 2,
            h // 2,
            text=text,
            fill="#9ca3af",
            font=FONT_NOTICE,
            justify=tk.CENTER,
            width=max(100, w - 40),
            tags="notice",
        )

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
            has_remotes = bool(self._remote_frames)
        self._local_imgtk = None
        self.canvas.delete("local")
        self.btn_cam.configure(text="🎥  Bật cam", style="TButton")
        if not has_remotes:
            self._set_canvas_notice("Camera đang tắt — sẵn sàng nhận video từ người tham gia")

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
            has_remotes = bool(self._remote_frames)
            need_remote = self._remote_dirty or (size_changed and has_remotes)
            remote_snapshot = dict(self._remote_frames) if need_remote else None
            if need_remote:
                self._remote_dirty = False

            has_local = self.cam_visible and self._local_frame_rgb is not None
            need_local = self._local_dirty or (size_changed and has_local)
            local_snapshot = self._local_frame_rgb if (need_local and self.cam_visible) else None
            if need_local:
                self._local_dirty = False

        if remote_snapshot is not None:
            self._render_remotes_main(remote_snapshot, w, h)

        if local_snapshot is not None:
            self._render_local_main(local_snapshot, w, h)

        if size_changed and not has_remotes and not has_local and self._notice_text:
            self._set_canvas_notice(self._notice_text)

        if self._in_room:
            self._render_job = self.after(RENDER_INTERVAL_MS, self._render_loop)

    def _render_remotes_main(self, remote_frames: Dict[str, Any], w: int, h: int) -> None:
        self.canvas.delete("remote")
        self._remote_imgtk.clear()

        if not remote_frames:
            if not self.cam_visible:
                notice = self._notice_text or "Camera đang tắt — sẵn sàng nhận video từ người tham gia"
                self._set_canvas_notice(notice)
            self.canvas.tag_raise("local")
            return

        if w < 20 or h < 20 or not self._media_render_available():
            self.canvas.tag_raise("local")
            return

        count = len(remote_frames)
        cols = max(1, math.ceil(math.sqrt(count)))
        rows = max(1, math.ceil(count / cols))
        cell_w = w // cols
        cell_h = h // rows
        if cell_w <= 0 or cell_h <= 0:
            self.canvas.tag_raise("local")
            return

        self.canvas.delete("notice")
        pad = 4 if (cell_w > 16 and cell_h > 16) else 0
        for idx, (user, frame) in enumerate(remote_frames.items()):
            r, c = divmod(idx, cols)
            card_x1 = c * cell_w + pad
            card_y1 = r * cell_h + pad
            card_x2 = (c + 1) * cell_w - pad
            card_y2 = (r + 1) * cell_h - pad
            inner_w = max(1, card_x2 - card_x1)
            inner_h = max(1, card_y2 - card_y1)

            try:
                pil_img = self._to_pil_image(frame)
                if pil_img is None:
                    continue
                src_w, src_h = pil_img.size
                fit_w, fit_h, off_x, off_y = compute_aspect_fit(src_w, src_h, inner_w, inner_h)
                resized = pil_img.resize((fit_w, fit_h))
                imgtk = ImageTk.PhotoImage(image=resized)
            except Exception:
                continue

            self._remote_imgtk[user] = imgtk
            self.canvas.create_rectangle(
                card_x1,
                card_y1,
                card_x2,
                card_y2,
                fill="#111827",
                outline="#1f2937",
                width=1,
                tags="remote",
            )
            self.canvas.create_image(
                card_x1 + off_x,
                card_y1 + off_y,
                anchor=tk.NW,
                image=imgtk,
                tags="remote",
            )

            label_str = str(user)
            bx = card_x1 + 8
            by = card_y1 + 8
            est_w = max(36, len(label_str) * 8 + 16)
            badge_rect = self.canvas.create_rectangle(
                bx,
                by,
                min(card_x2 - 4, bx + est_w),
                by + 24,
                fill="#0f172a",
                outline="#1f2937",
                width=1,
                tags="remote",
            )
            badge_text = self.canvas.create_text(
                bx + 8,
                by + 3,
                anchor=tk.NW,
                text=label_str,
                fill="#e5e7eb",
                font=FONT_OVERLAY,
                tags="remote",
            )
            bbox = self.canvas.bbox(badge_text)
            if bbox:
                self.canvas.coords(
                    badge_rect,
                    bbox[0] - 8,
                    bbox[1] - 3,
                    min(card_x2 - 4, bbox[2] + 8),
                    bbox[3] + 3,
                )

        # Always keep local PiP thumbnail above remote grid
        self.canvas.tag_raise("local")

    def _render_local_main(self, frame: Any, w: int, h: int) -> None:
        if not self.cam_visible or w < 20 or h < 20 or not self._media_render_available():
            return

        max_pip_w = min(208, max(1, w - 24))
        max_pip_h = min(117, max(1, h - 24))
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

        border_pad = 2
        x2 = w - 12
        y2 = h - 12
        x1 = x2 - fit_w - border_pad * 2
        y1 = y2 - fit_h - border_pad * 2

        self.canvas.delete("local")
        self.canvas.delete("notice")
        self.canvas.create_rectangle(
            x1,
            y1,
            x2,
            y2,
            fill="#0b1220",
            outline="#10b981",
            width=2,
            tags="local",
        )
        self.canvas.create_image(
            x1 + border_pad,
            y1 + border_pad,
            anchor=tk.NW,
            image=self._local_imgtk,
            tags="local",
        )

        lx = x1 + 6
        ly = y1 + 6
        pip_badge_rect = self.canvas.create_rectangle(
            lx,
            ly,
            lx + 30,
            ly + 16,
            fill="#0f172a",
            outline="#10b981",
            width=1,
            tags="local",
        )
        pip_badge_txt = self.canvas.create_text(
            lx + 5,
            ly + 1,
            anchor=tk.NW,
            text="Bạn",
            fill="#ecfdf5",
            font=FONT_PIP_BADGE,
            tags="local",
        )
        bbox = self.canvas.bbox(pip_badge_txt)
        if bbox:
            self.canvas.coords(
                pip_badge_rect,
                bbox[0] - 4,
                bbox[1] - 1,
                bbox[2] + 4,
                bbox[3] + 1,
            )
        self.canvas.tag_raise("local")

    # ------------------- Media lifecycle -------------------
    def start_video_receiver(self) -> bool:
        """Join UDP video room in receive-only mode (cam_enabled=False)."""
        self._in_room = True
        self._last_video_error = None
        self._start_render_loop()

        if VideoCallClient is None or not self._media_render_available():
            self._set_canvas_notice(
                "Chưa cài đặt Pillow hoặc OpenCV.\nChế độ video không khả dụng (chat/âm thanh vẫn hoạt động)."
            )
            return False

        self.stop_media()
        self._in_room = True
        self._start_render_loop()

        host, port = self._video_endpoint()
        room = getattr(self.app, "room", None) or "default"
        user = getattr(self.app, "username", None) or "guest"
        try:
            client = VideoCallClient(
                host,
                port,
                on_remote_frame=self._on_remote_frame,
                on_local_frame=self._on_local_frame,
                on_error=self._on_video_error,
            )
            client.start(room, user, cam_enabled=False)
            self.vclient = client
            self.cam_visible = False
            self.btn_cam.configure(text="🎥  Bật cam", style="TButton")
            self._set_canvas_notice("Camera đang tắt — sẵn sàng nhận video từ người tham gia")
            return True
        except Exception as e:
            logger.warning("Could not start video receiver: %s", e)
            self.vclient = None
            self.cam_visible = False
            self._set_canvas_notice(f"Video không khả dụng: {e}")
            return False

    def stop_media(self) -> None:
        """Stop VideoCallClient and render loop safely."""
        self._stop_render_loop()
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

        self._remote_imgtk.clear()
        self._local_imgtk = None
        self.canvas.delete("all")

        self.txt_chat.configure(state=tk.NORMAL)
        self.txt_chat.delete("1.0", tk.END)
        self.txt_chat.configure(state=tk.DISABLED)
        self.ent_chat.delete(0, tk.END)

        self.lst_users.delete(0, tk.END)
        self._room_name = "Phòng"
        self._count = 0
        self.lbl_title.configure(text=self._title_text())

        self.btn_mic.configure(text="🎙  Bật mic", style="TButton")
        self.btn_cam.configure(text="🎥  Bật cam", style="TButton")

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
            try:
                client = VideoCallClient(
                    host,
                    port,
                    on_remote_frame=self._on_remote_frame,
                    on_local_frame=self._on_local_frame,
                    on_error=self._on_video_error,
                )
                client.start(
                    self.app.room or "default",
                    self.app.username or "guest",
                    cam_enabled=False,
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
        if self.cam_visible:
            self.btn_cam.configure(text="🎥  Tắt cam", style="Success.TButton")
        else:
            self._sync_cam_disabled_ui()

    # ------------------- Mic & Audio Sliders -------------------
    def _toggle_mic(self) -> None:
        on = bool(self.app.toggle_mic())
        self.btn_mic.configure(
            text="🎙  Tắt mic" if on else "🎙  Bật mic",
            style="Success.TButton" if on else "TButton",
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
        return f"{self._room_name}  •  {self._count} người"

    def set_room(self, name: str) -> None:
        self._room_name = f"Phòng: {name}"
        self.lbl_title.configure(text=self._title_text())

    def set_participants(self, users: List[str]) -> None:
        self._count = len(users)
        self.lst_users.delete(0, tk.END)
        for u in users:
            self.lst_users.insert(tk.END, u)
        self.lbl_title.configure(text=self._title_text())

    def user_joined(self, who: Optional[str]) -> None:
        if not who:
            return
        existing = [self.lst_users.get(i) for i in range(self.lst_users.size())]
        if who not in existing:
            self.lst_users.insert(tk.END, who)
            self._count += 1
            self.lbl_title.configure(text=self._title_text())
        self.append_chat(f"* {who} đã tham gia vào phòng *")

    def user_left(self, who: Optional[str]) -> None:
        if not who:
            return
        items = [self.lst_users.get(i) for i in range(self.lst_users.size())]
        self.lst_users.delete(0, tk.END)
        self._count = 0
        for name in items:
            if name != who:
                self.lst_users.insert(tk.END, name)
                self._count += 1
        self.lbl_title.configure(text=self._title_text())
        self.append_chat(f"* {who} đã rời đi *")
        with self._frame_lock:
            if who in self._remote_frames:
                del self._remote_frames[who]
                self._remote_dirty = True

    def append_chat(self, line: str) -> None:
        self.txt_chat.configure(state=tk.NORMAL)
        self.txt_chat.insert(tk.END, line + "\n")
        self.txt_chat.configure(state=tk.DISABLED)
        self.txt_chat.see(tk.END)

    def _send_chat(self) -> None:
        text = self.ent_chat.get().strip()
        if not text:
            return
        ok = self.app.send_chat(text)
        if ok is False:
            return
        if getattr(self.app, "username", None):
            self.append_chat(f"{self.app.username}: {text}")
        self.ent_chat.delete(0, tk.END)
