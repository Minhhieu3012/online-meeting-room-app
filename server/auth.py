"""Quản lý người dùng (thread-safe UserStore) và phiên đăng nhập (in-memory sessions)."""
import asyncio
import hmac
import os
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Dict, Optional, Tuple

from .utils import (
    hash_password, verify_password, read_json, write_json,
    generate_session_key
)


def _default_users_db() -> Path:
    env_path = os.environ.get("HPH_USERS_DB", "").strip()
    if env_path:
        return Path(env_path)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "users_db.json"
    return Path(__file__).with_name("users_db.json")


USERS_DB = _default_users_db()


# ===============================
# Quản lý người dùng
# ===============================
class UserStore:
    def __init__(self, path: Optional[Path] = None):
        self.path = Path(path) if path is not None else _default_users_db()
        self._lock = threading.RLock()
        self.data = {"users": {}}
        self.load()

    def load(self):
        with self._lock:
            data = read_json(str(self.path), {"users": {}})
            if not isinstance(data, dict) or not isinstance(data.get("users"), dict):
                data = {"users": {}}
            self.data = data

    def save(self):
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            write_json(str(self.path), self.data)

    def exists(self, username: str) -> bool:
        with self._lock:
            return username in self.data["users"]

    def add_user(self, username: str, password: str) -> bool:
        if self.exists(username):
            return False
        # Chạy PBKDF2 bên ngoài lock để không chặn các luồng đăng nhập khác
        salt_hex, hash_hex = hash_password(password)
        with self._lock:
            if username in self.data["users"]:
                return False
            self.data["users"][username] = {
                "salt": salt_hex,
                "hash": hash_hex,
                "created_at": int(time.time()),
            }
            self.save()
            return True

    def verify(self, username: str, password: str) -> bool:
        with self._lock:
            user = self.data["users"].get(username)
            if not user:
                return False
            salt_hex = user["salt"]
            hash_hex = user["hash"]
        # Chạy PBKDF2 bên ngoài lock để nhiều đăng nhập xử lý song song
        return verify_password(password, salt_hex, hash_hex)


# ===============================
# Khởi tạo store (trống, không seed user mặc định)
# ===============================
_store = UserStore()


# ===============================
# Quản lý phiên (in-memory, thread-safe)
# sessions: username -> {"token": str, "key": bytes, ...}
# ===============================
_sessions: Dict[str, Dict] = {}
_sessions_lock = threading.Lock()


# ===============================
# API chính cho TCP server gọi
# ===============================
def login_or_register(username: str, password: str) -> Tuple[bool, str]:
    """
    Nếu user tồn tại -> xác thực.
    Nếu chưa tồn tại -> tự động đăng ký.
    Trả về (ok, message).
    """
    if _store.exists(username):
        if _store.verify(username, password):
            return True, "Login successful"
        return False, "Invalid credentials"
    if _store.add_user(username, password):
        return True, "User registered automatically"
    if _store.verify(username, password):
        return True, "Login successful"
    return False, "Invalid credentials"


async def async_login_or_register(username: str, password: str) -> Tuple[bool, str]:
    """Chạy login_or_register (PBKDF2) trong worker thread để không block event loop."""
    return await asyncio.to_thread(login_or_register, username, password)


def create_session(username: str) -> Tuple[str, bytes]:
    """Tạo session mới: sinh token và khóa AES."""
    token = uuid.uuid4().hex
    key = generate_session_key()
    now = time.time()
    with _sessions_lock:
        _sessions[username] = {
            "token": token,
            "key": key,
            "created_at": now,
            "last_seen": now,
        }
    return token, key


def end_session(username: str) -> None:
    with _sessions_lock:
        _sessions.pop(username, None)


def touch_session(username: str) -> None:
    with _sessions_lock:
        sess = _sessions.get(username)
        if sess is not None:
            sess["last_seen"] = time.time()


def get_session_key(username: str) -> Optional[bytes]:
    with _sessions_lock:
        sess = _sessions.get(username)
        return sess["key"] if sess else None


def verify_token(username: str, token: str) -> bool:
    if not isinstance(token, str) or not token:
        return False
    with _sessions_lock:
        sess = _sessions.get(username)
        expected = sess.get("token") if sess else None
    if not isinstance(expected, str) or not expected:
        return False
    return hmac.compare_digest(expected, token)
