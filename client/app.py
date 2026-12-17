"""
HPH Meeting – GUI Client Application (modular views)

Chạy bằng:
    python -m client
"""
from __future__ import annotations

import base64
import inspect
import json
import logging
import queue
import select
import socket
import ssl
import struct
import threading
import tkinter as tk
from tkinter import messagebox, ttk
from typing import Any, Optional

# --- imports view (ổn định khi chạy -m) ---
try:
    from client.gui_lobby import LobbyView
    from client.gui_login import LoginView
    from client.gui_room import RoomView
except Exception:  # fallback khi chạy trực tiếp file
    from gui_lobby import LobbyView
    from gui_login import LoginView
    from gui_room import RoomView

# --- design system ---
try:
    from client.theme import FONT_BASE as FONT_BASE_T
    from client.theme import FONT_H1 as FONT_H1_T
    from client.theme import FONT_SMALL as FONT_SMALL_T
    from client.theme import FONT_TITLE as FONT_TITLE_T
    from client.theme import (
        MEET_PALETTE,
        apply_meet_theme,
    )
except Exception:  # fallback khi chạy trực tiếp file
    from theme import FONT_BASE as FONT_BASE_T
    from theme import FONT_H1 as FONT_H1_T
    from theme import FONT_SMALL as FONT_SMALL_T
    from theme import FONT_TITLE as FONT_TITLE_T
    from theme import (
        MEET_PALETTE,
        apply_meet_theme,
    )

# --- config & crypto helpers ---
from client import config as config_client
from server.tls import create_client_ssl_context
from server.utils import CRYPTO_AVAILABLE, aes_decrypt, aes_encrypt

logger = logging.getLogger("HPH-Client")

MAX_MSG_SIZE = 1024 * 1024  # 1 MB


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


# ============================ TCP JSON CLIENT ============================= #
class TCPJsonClient:
    """Length-prefixed JSON over TCP; AES-256-GCM after login_ok."""

    MAX_MSG_SIZE = MAX_MSG_SIZE

    def __init__(
        self,
        host: str,
        port: int,
        tls_enabled: Optional[bool] = None,
        tls_cafile: Optional[str] = None,
        tls_insecure: Optional[bool] = None,
        ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.tls_enabled: bool = (
            bool(config_client.TLS_ENABLED) if tls_enabled is None else bool(tls_enabled)
        )
        self.tls_cafile: str = (
            str(config_client.TLS_CAFILE) if tls_cafile is None else str(tls_cafile)
        )
        self.tls_insecure: bool = (
            bool(config_client.TLS_INSECURE) if tls_insecure is None else bool(tls_insecure)
        )
        self.ssl_context: Optional[ssl.SSLContext] = ssl_context
        self.sock: Optional[socket.socket] = None
        self.aes_key: Optional[bytes] = None
        self._rx_thread: Optional[threading.Thread] = None
        self._rx_queue: "queue.Queue[dict]" = queue.Queue()
        self._send_lock = threading.Lock()
        self._alive = False

    # --- send ---
    def _send_plain(self, obj: dict) -> None:
        data = json.dumps(obj).encode("utf-8")
        if len(data) > self.MAX_MSG_SIZE:
            raise ValueError("Message too large")
        header = struct.pack("!I", len(data))
        with self._send_lock:
            sock = self.sock
            if sock is None:
                raise ConnectionError("Not connected")
            sock.sendall(header + data)

    def _send_secure(self, obj: dict) -> None:
        if not CRYPTO_AVAILABLE:
            raise RuntimeError("Cryptography not installed")
        key = self.aes_key
        if key is None:
            raise RuntimeError("AES session key not established")
        blob = aes_encrypt(json.dumps(obj).encode("utf-8"), key)
        if len(blob) > self.MAX_MSG_SIZE:
            raise ValueError("Message too large")
        header = struct.pack("!I", len(blob))
        with self._send_lock:
            sock = self.sock
            if sock is None:
                raise ConnectionError("Not connected")
            sock.sendall(header + blob)

    def send(self, obj: dict) -> None:
        if self.sock is None:
            raise ConnectionError("Not connected")
        # Never send plaintext once AES session key is active
        if self.aes_key is None:
            self._send_plain(obj)
        else:
            self._send_secure(obj)

    # --- recv ---
    def _recv_exact(
        self,
        sock: socket.socket,
        n: int,
        *,
        allow_initial_timeout: bool = False,
    ) -> bytes:
        data = bytearray()
        is_ssl = isinstance(sock, ssl.SSLSocket)
        while len(data) < n:
            if not self._alive or self.sock is not sock:
                raise ConnectionError("Connection closed during recv")
            has_pending = False
            if is_ssl:
                with self._send_lock:
                    if self.sock is not sock:
                        raise ConnectionError("Connection closed during recv")
                    has_pending = sock.pending() > 0
            if not has_pending:
                readable, _, _ = select.select([sock], [], [], 0.05)
                if not readable:
                    if allow_initial_timeout and len(data) == 0:
                        raise socket.timeout()
                    continue
            try:
                with self._send_lock:
                    if self.sock is not sock:
                        raise ConnectionError("Connection closed during recv")
                    if is_ssl:
                        sock.settimeout(0.1)
                    try:
                        chunk = sock.recv(n - len(data))
                    finally:
                        if is_ssl:
                            sock.settimeout(5.0)
            except socket.timeout:
                if allow_initial_timeout and len(data) == 0:
                    raise
                if not self._alive or self.sock is not sock:
                    raise ConnectionError("Connection closed during recv") from None
                continue
            if not chunk:
                raise ConnectionError("Connection closed during recv")
            data.extend(chunk)
        return bytes(data)

    def _read_plain(self, sock: Optional[socket.socket] = None) -> dict:
        s = sock or self.sock
        if s is None:
            raise ConnectionError("Not connected")
        (length,) = struct.unpack("!I", self._recv_exact(s, 4, allow_initial_timeout=True))
        if length == 0 or length > self.MAX_MSG_SIZE:
            raise ValueError(f"Invalid message size: {length}")
        raw = self._recv_exact(s, length, allow_initial_timeout=False)
        return json.loads(raw.decode("utf-8"))

    def _read_secure(self, sock: Optional[socket.socket] = None, key: Optional[bytes] = None) -> dict:
        s = sock or self.sock
        k = key if key is not None else self.aes_key
        if s is None or k is None:
            raise ConnectionError("Secure channel not established")
        (length,) = struct.unpack("!I", self._recv_exact(s, 4, allow_initial_timeout=True))
        if length == 0 or length > self.MAX_MSG_SIZE:
            raise ValueError(f"Invalid message size: {length}")
        blob = self._recv_exact(s, length, allow_initial_timeout=False)
        plain = aes_decrypt(blob, k)
        return json.loads(plain.decode("utf-8"))

    def connect(self, host: Optional[str] = None, port: Optional[int] = None) -> None:
        if host is not None:
            self.host = host
        if port is not None:
            self.port = int(port)

        if self.sock is not None:
            self.close()

        # Drain any stale messages from a previous connection
        while not self._rx_queue.empty():
            try:
                self._rx_queue.get_nowait()
            except queue.Empty:
                break

        self.aes_key = None
        raw_sock = socket.create_connection((self.host, self.port), timeout=5)
        sock: socket.socket = raw_sock
        if self.ssl_context is not None or self.tls_enabled:
            try:
                ctx = self.ssl_context or create_client_ssl_context(
                    cafile=self.tls_cafile or None,
                    insecure=self.tls_insecure,
                )
                sock = ctx.wrap_socket(raw_sock, server_hostname=self.host)
            except Exception:
                try:
                    raw_sock.close()
                except Exception:
                    pass
                raise
        sock.settimeout(5.0)
        self.sock = sock
        self._alive = True
        self._rx_thread = threading.Thread(target=self._rx_loop, args=(sock,), daemon=True)
        self._rx_thread.start()

    def close(self) -> None:
        self._alive = False
        sock = self.sock
        rx_thread = self._rx_thread
        self.sock = None
        self.aes_key = None
        self._rx_thread = None
        if (
            rx_thread is not None
            and rx_thread is not threading.current_thread()
            and rx_thread.is_alive()
        ):
            rx_thread.join(timeout=1.5)
        if sock is not None:
            with self._send_lock:
                try:
                    sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass

    def _rx_loop(self, sock: socket.socket) -> None:
        while self._alive and self.sock is sock:
            try:
                key = self.aes_key
                msg = self._read_secure(sock, key) if key else self._read_plain(sock)
                if isinstance(msg, dict) and msg.get("type") == "login_ok":
                    key_b64 = msg.get("aes_key_b64")
                    if key_b64:
                        try:
                            self.aes_key = base64.b64decode(key_b64)
                        except Exception:
                            self.aes_key = None
                self._rx_queue.put(msg)
            except socket.timeout:
                continue
            except Exception as e:
                was_alive = self._alive and (self.sock is sock)
                if self.sock is sock:
                    self._alive = False
                    self.sock = None
                    self.aes_key = None
                with self._send_lock:
                    try:
                        sock.close()
                    except Exception:
                        pass
                if was_alive:
                    self._rx_queue.put({"type": "_disconnected", "error": str(e)})
                break

    def get_message_nowait(self) -> Optional[dict]:
        try:
            return self._rx_queue.get_nowait()
        except queue.Empty:
            return None


# ================================ THEME ================================== #
PALETTE = MEET_PALETTE
FONT_TITLE = FONT_TITLE_T
FONT_H1 = FONT_H1_T
FONT_BASE = FONT_BASE_T
FONT_SMALL = FONT_SMALL_T


# ============================== MAIN APP ================================= #
class MeetingApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("HPH Meet")
        self.geometry("1200x740")
        self.minsize(960, 600)
        self.configure(bg=MEET_PALETTE["bg"])

        # Networking
        self.client = TCPJsonClient(config_client.SERVER_HOST, config_client.TCP_PORT)
        self.username: Optional[str] = None
        self.token: Optional[str] = None
        self.room: Optional[str] = None
        self.media_key: Optional[bytes] = None
        self.current_view: Optional[str] = None
        self._closing = False
        self._pump_job: Optional[str] = None

        # Optional audio client (video is managed by RoomView)
        self.voice: Optional[Any] = None
        self.mic_on: bool = False
        self.mic_gain: float = 1.8
        self.playback_volume: float = 1.5
        self._media_errors: "queue.Queue[str]" = queue.Queue()
        self._last_voice_error: Optional[str] = None

        # Styles
        self._init_style()

        # View container
        self.container = ttk.Frame(self)
        self.container.pack(fill=tk.BOTH, expand=True)

        # Init views
        self.views: dict[str, ttk.Frame] = {}
        self.views["LoginView"] = LoginView(self.container, app=self)
        self.views["LobbyView"] = LobbyView(self.container, app=self)
        self.views["RoomView"] = RoomView(self.container, app=self)
        for v in self.views.values():
            v.grid(row=0, column=0, sticky="nsew")
        self.container.grid_rowconfigure(0, weight=1)
        self.container.grid_columnconfigure(0, weight=1)

        self.protocol("WM_DELETE_WINDOW", self._on_close)

        self.show("LoginView")
        self._pump_job = self.after(60, self._pump_network)

    # --------------------- Styling --------------------- #
    def _init_style(self) -> None:
        style = ttk.Style(self)
        apply_meet_theme(style)

    # --------------------- View switch --------------------- #
    def show(self, name: str) -> None:
        prev = self.current_view
        if prev and prev != name and prev in self.views:
            prev_frame = self.views[prev]
            if hasattr(prev_frame, "on_hide"):
                try:
                    prev_frame.on_hide()
                except Exception:
                    pass

        self.current_view = name
        frame = self.views[name]
        frame.tkraise()
        if hasattr(frame, "on_show"):
            try:
                frame.on_show()
            except Exception:
                pass

    # --------------------- Cleanup / Shutdown --------------------- #
    def _stop_all_media(self) -> None:
        voice = self.voice
        self.voice = None
        self.mic_on = False
        self._last_voice_error = None
        if voice is not None:
            try:
                voice.stop()
            except Exception:
                pass

        rv = self.views.get("RoomView")
        if rv is not None and hasattr(rv, "stop_media"):
            try:
                rv.stop_media()
            except Exception:
                pass

    def _on_voice_error(self, err: str) -> None:
        """Thread-safe error callback passed to VoiceChatClient."""
        if err:
            self._media_errors.put(str(err))

    def _on_close(self) -> None:
        if self._closing:
            return
        self._closing = True
        if self._pump_job is not None:
            try:
                self.after_cancel(self._pump_job)
            except Exception:
                pass
            self._pump_job = None

        self._stop_all_media()

        lv = self.views.get("LobbyView")
        if lv is not None and hasattr(lv, "on_hide"):
            try:
                lv.on_hide()
            except Exception:
                pass

        if self.client.sock is not None:
            try:
                self.client.send({"type": "logout", "payload": {}})
            except Exception:
                pass
        self.client.close()
        self.destroy()

    # --------------------- Networking pump --------------------- #
    def _pump_network(self) -> None:
        self._pump_job = None
        if self._closing:
            return

        # Drain background audio errors safely on Tk main thread
        while True:
            try:
                err = self._media_errors.get_nowait()
            except queue.Empty:
                break
            if err != self._last_voice_error:
                self._last_voice_error = err
                logger.warning("Voice client error: %s", err)
                rv = self.views.get("RoomView")
                if self.room and rv is not None and hasattr(rv, "append_chat"):
                    rv.append_chat(f"[Audio] {err}")

        while True:
            msg = self.client.get_message_nowait()
            if msg is None:
                break
            self._handle_message(msg)

        if not self._closing:
            self._pump_job = self.after(60, self._pump_network)

    def _start_room_media(self) -> None:
        """Auto-start voice & video in receive-only mode when joining a room."""
        if not self.room:
            return
        rv = self.views.get("RoomView")

        # 1. Start VoiceChatClient in receive-only mode (mic_enabled=False)
        try:
            from media.voice_chat import VoiceChatClient

            voice = VoiceChatClient(
                self.client.host,
                config_client.UDP_PORT_VOICE,
                on_error=self._on_voice_error,
            )
            self._apply_audio_settings(voice)
            token = self.__dict__.get("token") or ""
            media_key = self.__dict__.get("media_key")
            start_kwargs: dict[str, Any] = {"mic_enabled": False}
            if _supports_kwarg(voice.start, "token"):
                start_kwargs["token"] = token
            if _supports_kwarg(voice.start, "media_key"):
                start_kwargs["media_key"] = media_key
            voice.start(self.room, self.username or "user", **start_kwargs)
            self.voice = voice
            self._apply_audio_settings(voice)
            self.mic_on = False
        except Exception as e:
            logger.warning("Voice receiver unavailable: %s", e)
            self.voice = None
            self.mic_on = False
            if rv is not None and hasattr(rv, "append_chat"):
                rv.append_chat(f"[Hệ thống] Âm thanh không khả dụng: {e}")

        # 2. Start RoomView video receiver in receive-only mode (cam_enabled=False)
        if rv is not None and hasattr(rv, "start_video_receiver"):
            rv.start_video_receiver()

    def _handle_message(self, msg: dict) -> None:
        t = msg.get("type")
        p = msg.get("payload") or {}

        if t == "_disconnected":
            self._stop_all_media()
            rv = self.views.get("RoomView")
            if rv is not None and hasattr(rv, "reset_room"):
                rv.reset_room()
            self.room = None
            self.username = None
            self.token = None
            self.media_key = None
            err = msg.get("error") or "Kết nối đã đóng"
            self.show("LoginView")
            lv = self.views.get("LoginView")
            if lv is not None and hasattr(lv, "set_status"):
                lv.set_status(f"Mất kết nối server: {err}", ok=False)
            return

        if not msg.get("ok", True) or t == "error":
            err = msg.get("error", "Unknown error")
            if self.current_view == "LoginView":
                self.username = None
                self.token = None
                lv = self.views.get("LoginView")
                if lv is not None and hasattr(lv, "set_status"):
                    lv.set_status(err, ok=False)
            else:
                messagebox.showerror("Server", err)
            return

        if t == "login_ok":
            if msg.get("username"):
                self.username = msg.get("username")
            self.token = msg.get("token")
            lv = self.views.get("LoginView")
            if lv is not None and hasattr(lv, "set_status"):
                lv.set_status("Đăng nhập thành công!", ok=True)
            # LobbyView.on_show() already triggers refresh_rooms()
            self.show("LobbyView")
        elif t == "rooms":
            lobby = self.views.get("LobbyView")
            if lobby is not None and hasattr(lobby, "populate_rooms"):
                lobby.populate_rooms(msg.get("rooms", []))
        elif t == "create_room_ok":
            r = msg.get("room")
            if r and self.room != r:
                self.join_room(r)
        elif t == "join_room_ok":
            self._stop_all_media()
            self.room = msg.get("room")
            key_b64 = msg.get("media_key_b64")
            if key_b64:
                try:
                    self.media_key = base64.b64decode(key_b64)
                except Exception:
                    self.media_key = None
            else:
                self.media_key = None
            rv = self.views.get("RoomView")
            if rv is not None:
                if hasattr(rv, "reset_room"):
                    rv.reset_room()
                if hasattr(rv, "set_room"):
                    rv.set_room(self.room or "")
                if hasattr(rv, "set_participants"):
                    rv.set_participants(msg.get("users", []))
                if hasattr(rv, "append_chat"):
                    rv.append_chat(f"— đã tham gia phòng {self.room} —")
            self.show("RoomView")
            self._start_room_media()
        elif t == "leave_room_ok":
            if self.room is None or self.room == msg.get("room"):
                self.room = None
                self.media_key = None
        elif t == "participant_joined":
            rv = self.views.get("RoomView")
            if rv is not None and hasattr(rv, "user_joined"):
                rv.user_joined(msg.get("from"))
        elif t == "participant_left":
            rv = self.views.get("RoomView")
            if rv is not None and hasattr(rv, "user_left"):
                rv.user_left(msg.get("from"))
        elif t == "chat":
            rv = self.views.get("RoomView")
            if rv is not None and hasattr(rv, "append_chat"):
                rv.append_chat(f"{msg.get('from')}: {p.get('text', '')}")
        elif t == "dm":
            rv = self.views.get("RoomView")
            if rv is not None and hasattr(rv, "append_chat"):
                rv.append_chat(f"[DM] {msg.get('from')}: {p.get('text', '')}")

    # --------------------- Safe TCP send helper --------------------- #
    def _send_safe(self, obj: dict) -> bool:
        try:
            self.client.send(obj)
            return True
        except Exception as e:
            logger.warning("TCP send failed: %s", e)
            if self.current_view == "LoginView":
                self.client.close()
                self.username = None
                self.token = None
                lv = self.views.get("LoginView")
                if lv is not None and hasattr(lv, "set_status"):
                    lv.set_status(f"Không gửi được dữ liệu tới server: {e}", ok=False)
            else:
                messagebox.showerror("Kết nối", f"Không gửi được dữ liệu tới server: {e}")
            return False

    # --------------------- App actions (called by views) ------------------ #
    def do_login(self, username: str, email: str, server_host: Optional[str] = None) -> None:
        target_host = (server_host or config_client.SERVER_HOST).strip() or config_client.SERVER_HOST
        lv = self.views.get("LoginView")
        self.token = None

        # Close stale or different-host connection before login
        if self.client.sock is not None and (
            self.client.host != target_host or self.client.aes_key is not None
        ):
            self.client.close()

        if self.client.sock is None:
            self.client.host = target_host
            try:
                self.client.connect()
            except Exception as e:
                if lv is not None and hasattr(lv, "set_status"):
                    lv.set_status(f"Không kết nối được server ({target_host}:{self.client.port}): {e}", ok=False)
                return

        self.username = username
        try:
            self.client.send(
                {
                    "type": "login",
                    "payload": {"username": username, "password": email or "nopass"},
                }
            )
        except Exception as e:
            self.client.close()
            self.username = None
            if lv is not None and hasattr(lv, "set_status"):
                lv.set_status(f"Không gửi được yêu cầu đăng nhập: {e}", ok=False)
            return

        if lv is not None and hasattr(lv, "set_status"):
            lv.set_status("Đang đăng nhập…", ok=None)

    def do_logout(self) -> None:
        self._stop_all_media()
        rv = self.views.get("RoomView")
        if rv is not None and hasattr(rv, "reset_room"):
            rv.reset_room()

        if self.client.sock is not None:
            try:
                self.client.send({"type": "logout", "payload": {}})
            except Exception:
                pass
        self.client.close()
        self.username = None
        self.token = None
        self.room = None
        self.media_key = None
        self.show("LoginView")

    def refresh_rooms(self) -> None:
        if self.client.sock is not None and self.client.aes_key is not None:
            try:
                self.client.send({"type": "list_rooms", "payload": {}})
            except Exception as e:
                logger.warning("refresh_rooms failed: %s", e)

    def create_room(self, room: str) -> None:
        self._send_safe({"type": "create_room", "payload": {"room": room}})

    def join_room(self, room: str) -> None:
        self._send_safe({"type": "join_room", "payload": {"room": room}})

    def leave_room(self) -> None:
        self._stop_all_media()
        rv = self.views.get("RoomView")
        if rv is not None and hasattr(rv, "reset_room"):
            rv.reset_room()
        if self.client.sock is not None and self.client.aes_key is not None:
            try:
                self.client.send({"type": "leave_room", "payload": {}})
            except Exception:
                pass
        self.room = None
        self.media_key = None
        self.show("LobbyView")

    def send_chat(self, text: str) -> bool:
        return self._send_safe({"type": "chat", "payload": {"text": text}})

    # --------------------- Audio control --------------------- #
    def _apply_audio_settings(self, voice: Optional[Any] = None) -> None:
        target = voice if voice is not None else getattr(self, "voice", None)
        if target is None:
            return
        gain = float(getattr(self, "mic_gain", 1.8))
        vol = float(getattr(self, "playback_volume", 1.5))

        if hasattr(target, "set_mic_gain") and callable(target.set_mic_gain):
            target.set_mic_gain(gain)
        else:
            target.mic_gain = gain

        if hasattr(target, "set_playback_volume") and callable(target.set_playback_volume):
            target.set_playback_volume(vol)
        else:
            target.volume_playback = vol

    def set_mic_gain(self, gain: float) -> None:
        clamped = max(0.2, min(5.0, float(gain)))
        self.mic_gain = clamped
        voice = getattr(self, "voice", None)
        if voice is not None:
            if hasattr(voice, "set_mic_gain") and callable(voice.set_mic_gain):
                voice.set_mic_gain(clamped)
            else:
                voice.mic_gain = clamped

    def set_playback_volume(self, volume: float) -> None:
        clamped = max(0.0, min(4.0, float(volume)))
        self.playback_volume = clamped
        voice = getattr(self, "voice", None)
        if voice is not None:
            if hasattr(voice, "set_playback_volume") and callable(voice.set_playback_volume):
                voice.set_playback_volume(clamped)
            else:
                voice.volume_playback = clamped

    def toggle_mic(self) -> bool:
        if not self.room:
            messagebox.showwarning("Audio", "Hãy tham gia phòng trước.")
            return False

        # If voice client is already running, toggle mic in-place (keep speaker alive!)
        if self.voice is not None:
            self._apply_audio_settings(self.voice)
            want_on = not self.mic_on
            try:
                actual = bool(self.voice.set_mic_enabled(want_on))
            except Exception as e:
                messagebox.showwarning("Audio", f"Không thể bật/tắt micro: {e}")
                return self.mic_on
            if want_on and not actual:
                messagebox.showwarning(
                    "Audio",
                    "Không tìm thấy micro hoặc không thể mở thiết bị thu âm.",
                )
            self.mic_on = actual
            return self.mic_on

        # Otherwise try starting VoiceChatClient with mic_enabled=True
        voice: Optional[Any] = None
        try:
            from media.voice_chat import VoiceChatClient

            voice = VoiceChatClient(
                self.client.host,
                config_client.UDP_PORT_VOICE,
                on_error=self._on_voice_error,
            )
            self._apply_audio_settings(voice)
            token = self.__dict__.get("token") or ""
            media_key = self.__dict__.get("media_key")
            start_kwargs: dict[str, Any] = {"mic_enabled": True}
            if _supports_kwarg(voice.start, "token"):
                start_kwargs["token"] = token
            if _supports_kwarg(voice.start, "media_key"):
                start_kwargs["media_key"] = media_key
            voice.start(self.room, self.username or "user", **start_kwargs)
            self.voice = voice
            self._apply_audio_settings(voice)
            self.mic_on = bool(getattr(voice, "mic_enabled", True))
            if not self.mic_on:
                messagebox.showwarning(
                    "Audio",
                    "Không tìm thấy micro (chế độ chỉ nghe vẫn đang hoạt động).",
                )
            return self.mic_on
        except Exception as e:
            if voice is not None:
                try:
                    voice.stop()
                except Exception:
                    pass
            self.voice = None
            self.mic_on = False
            messagebox.showwarning("Audio", f"Không thể bật micro (kiểm tra PyAudio/thiết bị): {e}")
            return False


# --------------------------------- MAIN ---------------------------------- #
def main() -> None:
    app = MeetingApp()
    app.mainloop()


if __name__ == "__main__":
    main()
