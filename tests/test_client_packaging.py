"""Client logic, Tkinter thread-safety, optional-dependency safety, and packaging smoke tests."""
from __future__ import annotations

import ast
import asyncio
import inspect
import re
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import pytest

import client.app as client_app
import client.config as config_client
import client.gui_lobby as gui_lobby
import client.gui_login as gui_login
import client.gui_room as gui_room
from client.app import TCPJsonClient
from tests.conftest import PROJECT_ROOT, start_test_tcp_server


def _wait_client_msg(client: TCPJsonClient, predicate=None, timeout: float = 2.0) -> dict:
    deadline = time.monotonic() + timeout
    seen = []
    while time.monotonic() < deadline:
        msg = client.get_message_nowait()
        if msg is not None:
            seen.append(msg)
            if predicate is None or predicate(msg):
                return msg
        else:
            time.sleep(0.01)
    raise AssertionError(f"Timed out waiting for TCPJsonClient message. Seen: {seen!r}")


def test_tcp_json_client_login_aes_reconnect_and_disconnect_detection():
    """End-to-end test of client.app.TCPJsonClient against live asyncio TCP server."""
    ready = threading.Event()
    stop_evt = threading.Event()
    srv_info = {}

    def run_server():
        async def _serve():
            srv, port = await start_test_tcp_server(host="127.0.0.1", port=0)
            srv_info["port"] = port
            srv_info["loop"] = asyncio.get_running_loop()
            srv_info["server"] = srv
            ready.set()
            while not stop_evt.is_set():
                await asyncio.sleep(0.05)
            srv.close()
            await srv.wait_closed()

        asyncio.run(_serve())

    t = threading.Thread(target=run_server, daemon=True)
    t.start()
    assert ready.wait(timeout=3.0)
    port = srv_info["port"]

    cli = TCPJsonClient("127.0.0.1", port)
    try:
        # 1) Connect, login (plaintext), switch automatically to AES-256-GCM
        cli.connect()
        cli.send({"type": "login", "payload": {"username": "gui_alice", "password": "pw"}})
        login_ok = _wait_client_msg(cli, lambda m: m.get("type") == "login_ok")
        assert login_ok["ok"] is True
        assert cli.aes_key is not None and len(cli.aes_key) == 32

        # 2) Encrypted round-trips work
        cli.send({"type": "create_room", "payload": {"room": "gui_room"}})
        created = _wait_client_msg(cli, lambda m: m.get("type") == "create_room_ok")
        assert created["room"] == "gui_room"

        cli.send({"type": "join_room", "payload": {"room": "gui_room"}})
        joined = _wait_client_msg(cli, lambda m: m.get("type") == "join_room_ok")
        assert joined["users"] == ["gui_alice"]

        # 3) Clean close resets sock & aes_key; reconnect works cleanly
        cli.send({"type": "logout", "payload": {}})
        cli.close()
        assert cli.sock is None
        assert cli.aes_key is None
        time.sleep(0.08)

        cli.connect(host="127.0.0.1", port=port)
        cli.send({"type": "login", "payload": {"username": "gui_alice", "password": "pw"}})
        relogin = _wait_client_msg(cli, lambda m: m.get("type") == "login_ok")
        assert relogin["ok"] is True
        assert cli.aes_key is not None

        # 4) Server-side sudden disconnect produces `_disconnected` message and clears sock/aes_key
        import server.tcp_state as tcp_state

        def force_drop_client():
            c = tcp_state.clients.get("gui_alice")
            if c is not None:
                c.writer.close()

        srv_info["loop"].call_soon_threadsafe(force_drop_client)
        disc = _wait_client_msg(cli, lambda m: m.get("type") == "_disconnected", timeout=3.0)
        assert disc["type"] == "_disconnected"
        assert cli.sock is None
        assert cli.aes_key is None
    finally:
        cli.close()
        stop_evt.set()
        t.join(timeout=3.0)


def test_client_modules_and_video_port_contract():
    # Modules imported cleanly above
    assert hasattr(client_app, "MeetingApp")
    assert hasattr(client_app, "main")
    assert hasattr(gui_login, "LoginView")
    assert hasattr(gui_lobby, "LobbyView")
    assert hasattr(gui_room, "RoomView")

    # Config defaults to localhost (127.0.0.1) unless HPH_SERVER_HOST env var overrides
    assert config_client.UDP_PORT_VOICE == 9999
    assert config_client.UDP_PORT_VIDEO == 10000
    assert config_client.TCP_PORT == 8888
    assert config_client.GATEWAY_PORT == 8765

    # Verify gui_room references UDP_PORT_VIDEO (10000) and NOT self.app.client.port
    src = inspect.getsource(gui_room)
    assert "UDP_PORT_VIDEO" in src
    assert "self.app.client.port" not in src

    # Dynamically verify _video_endpoint() resolves host + UDP_PORT_VIDEO (10000)
    class FakeClient:
        host = "10.0.0.5"
        port = 8888

    class FakeApp:
        client = FakeClient()

    fake_room_view = gui_room.RoomView.__new__(gui_room.RoomView)
    fake_room_view.app = FakeApp()
    assert fake_room_view._video_endpoint() == ("10.0.0.5", 10000)


def test_gui_room_background_callbacks_are_tk_thread_safe():
    """Verify _on_local_frame, _on_remote_frame, _on_video_error never touch Tk/ImageTk/canvas."""
    forbidden_names = {
        "ImageTk",
        "PhotoImage",
        "canvas",
        "winfo_width",
        "winfo_height",
        "create_image",
        "create_text",
        "tag_raise",
        "after",
        "tk",
        "ttk",
        "messagebox",
    }
    for meth_name in ("_on_local_frame", "_on_remote_frame", "_on_video_error"):
        fn = getattr(gui_room.RoomView, meth_name)
        tree = ast.parse(inspect.getsource(fn).lstrip())
        used_names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                used_names.add(node.id)
            elif isinstance(node, ast.Attribute):
                used_names.add(node.attr)
        overlap = forbidden_names & used_names
        assert not overlap, f"RoomView.{meth_name} touches unsafe Tk symbols: {overlap}"

    # Dynamically exercise _on_remote_frame from a real worker thread (zero Tk root created!)
    import io
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (32, 24), color=(10, 200, 30)).save(buf, format="JPEG")
    jpeg_bytes = buf.getvalue()

    fake_rv = gui_room.RoomView.__new__(gui_room.RoomView)
    fake_rv._frame_lock = threading.Lock()
    fake_rv._remote_frames = {}
    fake_rv._remote_dirty = False
    fake_rv._local_frame_rgb = None
    fake_rv._local_dirty = False
    fake_rv.cam_visible = False

    err_holder = []

    def worker():
        try:
            fake_rv._on_remote_frame("peer_1", jpeg_bytes)
        except Exception as exc:
            err_holder.append(exc)

    th = threading.Thread(target=worker)
    th.start()
    th.join(timeout=2.0)
    assert not err_holder
    assert "peer_1" in fake_rv._remote_frames
    assert fake_rv._remote_dirty is True


def test_optional_dependencies_soft_import_in_clean_subprocess():
    """Block PIL, cv2, numpy, pyaudio and verify gui_room, video_call, voice_chat all import cleanly."""
    script = """
import sys
from importlib.abc import MetaPathFinder

BLOCKED = {"PIL", "cv2", "numpy", "pyaudio"}

class Blocker(MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        root = fullname.split(".")[0]
        if root in BLOCKED:
            raise ImportError(f"Blocked optional dependency: {fullname}")
        return None

sys.meta_path.insert(0, Blocker())

import client.gui_room as gr
import media.video_call as vc
import media.voice_chat as vo

assert gr.Image is None and gr.ImageTk is None
assert gr.cv2 is None and gr.np is None
assert vc.cv2 is None
assert vo.pyaudio is None
print("SOFT_IMPORT_OK")
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"Soft-import failed:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "SOFT_IMPORT_OK" in proc.stdout


def test_requirements_files_valid_pip_syntax():
    req_line_re = re.compile(
        r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9,._-]+\])?"
        r"(\s*(==|!=|<=|>=|<|>|~=)\s*[A-Za-z0-9.*+_!-]+(\s*,\s*(==|!=|<=|>=|<|>|~=)\s*[A-Za-z0-9.*+_!-]+)*)?$"
    )
    try:
        from packaging.requirements import Requirement
    except Exception:
        Requirement = None

    expected_files = {
        PROJECT_ROOT / "requirements.txt": {"cryptography", "websockets", "numpy", "pillow", "opencv-python", "pyaudio"},
        PROJECT_ROOT / "gateway" / "requirements.txt": {"websockets", "cryptography"},
        PROJECT_ROOT / "client" / "requirements.txt": {"cryptography", "numpy", "pillow", "pyaudio", "opencv-python"},
    }

    for path, required_pkgs in expected_files.items():
        assert path.exists(), f"Missing requirements file: {path}"
        raw_lines = path.read_text(encoding="utf-8").splitlines()
        found_pkgs = set()
        for lineno, line in enumerate(raw_lines, start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if Requirement is not None:
                req = Requirement(stripped)
                found_pkgs.add(req.name.lower())
            else:
                assert req_line_re.fullmatch(stripped), f"Invalid requirement syntax in {path}:{lineno}: {stripped!r}"
                pkg_name = re.split(r"[<>=!~;\[\s]", stripped, maxsplit=1)[0].lower()
                found_pkgs.add(pkg_name)
        missing = required_pkgs - found_pkgs
        assert not missing, f"{path} missing required packages: {missing}"


def test_dead_files_removed():
    assert not (PROJECT_ROOT / "server" / "legacy_utils.py").exists()
    assert not (PROJECT_ROOT / "server" / "__pycache__" / "file_transfer.cpython-313.pyc").exists()
    assert not (PROJECT_ROOT / "client" / "gateway.py").exists()
    assert not (PROJECT_ROOT / "advanced_feature").exists()
    assert (PROJECT_ROOT / "client" / "__init__.py").exists()
    assert (PROJECT_ROOT / "client" / "__main__.py").exists()
    assert (PROJECT_ROOT / "media" / "__init__.py").exists()
    assert (PROJECT_ROOT / "server" / "config.py").exists()
    assert (PROJECT_ROOT / "client" / "config.py").exists()
