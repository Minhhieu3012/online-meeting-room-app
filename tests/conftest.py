"""Shared pytest fixtures and helpers for HPH Meeting integration tests.

Strictly isolates server state so `server/users_db.json` is never touched.
"""
from __future__ import annotations

import asyncio
import base64
import gc
import ssl
import struct
import sys
import tkinter as tk
from pathlib import Path
from tkinter import ttk
from typing import Any, Dict, Optional, Tuple

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import server.auth as server_auth
import server.tcp_state as tcp_state
from client.theme import apply_meet_theme
from server.protocol import read_any, send_any
from server.tcp_server import handle_client


@pytest.fixture(scope="session")
def tk_root():
    """Single session-scoped Tk root so Windows Tcl/Tk never re-initializes mid-process."""
    try:
        root = tk.Tk()
    except tk.TclError as exc:  # pragma: no cover - headless CI
        pytest.skip(f"Tk display not available: {exc}")
    root.withdraw()
    apply_meet_theme(ttk.Style(root))
    try:
        yield root
    finally:
        gc.collect()
        try:
            root.destroy()
        except tk.TclError:
            pass


@pytest.fixture
def tk_host(tk_root):
    """Per-test isolated container frame destroyed cleanly on the main thread."""
    frame = ttk.Frame(tk_root, style="TFrame")
    frame.pack(fill=tk.BOTH, expand=True)
    try:
        yield frame
    finally:
        try:
            frame.destroy()
        except tk.TclError:
            pass
        gc.collect()


@pytest.fixture(autouse=True)
def isolated_server_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Redirect UserStore to a temp file and clear global TCP/auth state between tests."""
    temp_db = tmp_path / "users_db.json"
    monkeypatch.setattr(server_auth, "_store", server_auth.UserStore(temp_db))
    server_auth._sessions.clear()
    tcp_state.clients.clear()
    tcp_state.rooms.clear()
    tcp_state.room_keys.clear()

    yield temp_db

    server_auth._sessions.clear()
    tcp_state.clients.clear()
    tcp_state.rooms.clear()
    tcp_state.room_keys.clear()


class AsyncTCPTestClient:
    """Async helper speaking the HPH Meeting TCP length-prefixed JSON / AES-GCM wire protocol."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader = reader
        self.writer = writer
        self.aes_key: Optional[bytes] = None
        self.username: Optional[str] = None
        self.token: Optional[str] = None

    @classmethod
    async def connect(
        cls,
        host: str,
        port: int,
        *,
        ssl_context: Optional[ssl.SSLContext] = None,
        server_hostname: Optional[str] = None,
    ) -> "AsyncTCPTestClient":
        kwargs: Dict[str, Any] = {}
        if ssl_context is not None:
            kwargs["ssl"] = ssl_context
            kwargs["server_hostname"] = server_hostname if server_hostname is not None else host
        reader, writer = await asyncio.open_connection(host, port, **kwargs)
        return cls(reader, writer)

    async def send(self, obj: Dict[str, Any], *, force_plain: bool = False) -> None:
        key = None if force_plain else self.aes_key
        await send_any(self.writer, obj, key)

    async def recv(self, timeout: float = 2.0, *, force_plain: bool = False) -> Dict[str, Any]:
        key = None if force_plain else self.aes_key
        return await asyncio.wait_for(read_any(self.reader, key), timeout=timeout)

    async def login(self, username: str, password: str = "secret@example.com") -> Dict[str, Any]:
        await self.send({"type": "login", "payload": {"username": username, "password": password}})
        resp = await self.recv()
        if resp.get("ok") and resp.get("type") == "login_ok":
            self.username = resp.get("username")
            self.token = resp.get("token")
            self.aes_key = base64.b64decode(resp["aes_key_b64"])
        return resp

    async def recv_until(
        self,
        predicate,
        timeout: float = 2.0,
    ) -> Dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        seen = []
        while True:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise AssertionError(f"Timed out waiting for matching message. Seen: {seen!r}")
            msg = await self.recv(timeout=remaining)
            seen.append(msg)
            if predicate(msg):
                return msg

    async def send_raw(self, data: bytes) -> None:
        self.writer.write(data)
        await self.writer.drain()

    async def close(self) -> None:
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except Exception:
            pass


async def start_test_tcp_server(
    host: str = "127.0.0.1",
    port: int = 0,
    *,
    ssl_context: Optional[ssl.SSLContext] = None,
) -> Tuple[asyncio.Server, int]:
    """Start TCP server on an ephemeral port and return (server, bound_port)."""
    srv = await asyncio.start_server(handle_client, host, port, ssl=ssl_context)
    bound_port = srv.sockets[0].getsockname()[1]
    return srv, bound_port


def pack_length_header(length: int) -> bytes:
    return struct.pack("!I", length)
