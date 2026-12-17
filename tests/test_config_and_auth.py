"""Tests for environment-driven config and thread-safe/async server auth."""
from __future__ import annotations

import asyncio
import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import client.config as client_config
import server.auth as server_auth
import server.config as server_config

PROJECT_ROOT = Path(__file__).resolve().parent.parent

SERVER_ENV_KEYS = (
    "HPH_SERVER_HOST",
    "HPH_TCP_PORT",
    "HPH_UDP_PORT_VOICE",
    "HPH_UDP_PORT_VIDEO",
    "HPH_GATEWAY_PORT",
    "HPH_USERS_DB",
    "HPH_TLS_CERT",
    "HPH_TLS_KEY",
    "HPH_TLS_ENABLED",
    "HPH_UDP_REQUIRE_AUTH",
    "HPH_CLIENT_QUEUE_SIZE",
    "HPH_SEND_TIMEOUT",
    "HPH_APP_NAME",
)

CLIENT_ENV_KEYS = (
    "HPH_SERVER_HOST",
    "HPH_TCP_PORT",
    "HPH_UDP_PORT_VOICE",
    "HPH_UDP_PORT_VIDEO",
    "HPH_GATEWAY_PORT",
    "HPH_TLS_ENABLED",
    "HPH_TLS_CAFILE",
    "HPH_TLS_INSECURE",
)


@pytest.fixture
def clean_config_env(monkeypatch: pytest.MonkeyPatch):
    """Clear HPH_* env vars for a test and restore/reload both config modules afterwards."""
    for key in set(SERVER_ENV_KEYS) | set(CLIENT_ENV_KEYS):
        monkeypatch.delenv(key, raising=False)
    try:
        yield monkeypatch
    finally:
        monkeypatch.undo()
        importlib.reload(server_config)
        importlib.reload(client_config)


# ---------------------------------------------------------------------------
# server.config
# ---------------------------------------------------------------------------

def test_server_config_defaults(clean_config_env):
    cfg = importlib.reload(server_config)

    assert cfg.SERVER_HOST == "0.0.0.0"
    assert cfg.TCP_PORT == 8888
    assert cfg.UDP_PORT_VOICE == 9999
    assert cfg.UDP_PORT == 9999
    assert cfg.UDP_PORT_VIDEO == 10000
    assert cfg.GATEWAY_PORT == 8765
    assert cfg.WS_PORT == 8765
    assert cfg.USERS_DB_PATH == ""
    assert cfg.TLS_CERTFILE == ""
    assert cfg.TLS_KEYFILE == ""
    assert cfg.TLS_ENABLED is False
    assert cfg.UDP_REQUIRE_AUTH is True
    assert cfg.CLIENT_QUEUE_SIZE == 256
    assert cfg.SEND_TIMEOUT == 5.0
    assert cfg.APP_NAME == "HPH Meeting – Server"


def test_server_config_env_overrides(clean_config_env: pytest.MonkeyPatch):
    mp = clean_config_env
    mp.setenv("HPH_SERVER_HOST", "127.0.0.1")
    mp.setenv("HPH_TCP_PORT", "18888")
    mp.setenv("HPH_UDP_PORT_VOICE", "19999")
    mp.setenv("HPH_UDP_PORT_VIDEO", "20000")
    mp.setenv("HPH_GATEWAY_PORT", "18765")
    mp.setenv("HPH_USERS_DB", "/tmp/custom_users.json")
    mp.setenv("HPH_TLS_CERT", "/tmp/cert.pem")
    mp.setenv("HPH_TLS_KEY", "/tmp/key.pem")
    mp.setenv("HPH_UDP_REQUIRE_AUTH", "false")
    mp.setenv("HPH_CLIENT_QUEUE_SIZE", "512")
    mp.setenv("HPH_SEND_TIMEOUT", "2.5")
    mp.setenv("HPH_APP_NAME", "Custom Server")

    cfg = importlib.reload(server_config)

    assert cfg.SERVER_HOST == "127.0.0.1"
    assert cfg.TCP_PORT == 18888
    assert cfg.UDP_PORT_VOICE == 19999
    assert cfg.UDP_PORT == 19999
    assert cfg.UDP_PORT_VIDEO == 20000
    assert cfg.GATEWAY_PORT == 18765
    assert cfg.WS_PORT == 18765
    assert cfg.USERS_DB_PATH == "/tmp/custom_users.json"
    assert cfg.TLS_CERTFILE == "/tmp/cert.pem"
    assert cfg.TLS_KEYFILE == "/tmp/key.pem"
    # Auto-enabled when both cert and key are provided and HPH_TLS_ENABLED is unset
    assert cfg.TLS_ENABLED is True
    assert cfg.UDP_REQUIRE_AUTH is False
    assert cfg.CLIENT_QUEUE_SIZE == 512
    assert cfg.SEND_TIMEOUT == 2.5
    assert cfg.APP_NAME == "Custom Server"


@pytest.mark.parametrize("raw,expected", [
    ("1", True),
    ("true", True),
    ("TRUE", True),
    ("Yes", True),
    ("on", True),
    ("0", False),
    ("false", False),
    ("NO", False),
    ("off", False),
])
def test_server_config_tls_enabled_bool_parsing(clean_config_env: pytest.MonkeyPatch, raw: str, expected: bool):
    clean_config_env.setenv("HPH_TLS_CERT", "/tmp/cert.pem")
    clean_config_env.setenv("HPH_TLS_KEY", "/tmp/key.pem")
    clean_config_env.setenv("HPH_TLS_ENABLED", raw)

    cfg = importlib.reload(server_config)
    assert cfg.TLS_ENABLED is expected


def test_server_config_empty_strings_use_defaults(clean_config_env: pytest.MonkeyPatch):
    for key in SERVER_ENV_KEYS:
        clean_config_env.setenv(key, "")

    cfg = importlib.reload(server_config)
    assert cfg.SERVER_HOST == "0.0.0.0"
    assert cfg.TCP_PORT == 8888
    assert cfg.CLIENT_QUEUE_SIZE == 256
    assert cfg.SEND_TIMEOUT == 5.0
    assert cfg.UDP_REQUIRE_AUTH is True
    assert cfg.TLS_ENABLED is False
    assert cfg.APP_NAME == "HPH Meeting – Server"


def test_server_config_invalid_values_raise_value_error(clean_config_env: pytest.MonkeyPatch):
    clean_config_env.setenv("HPH_TCP_PORT", "not-a-port")
    with pytest.raises(ValueError):
        importlib.reload(server_config)

    clean_config_env.delenv("HPH_TCP_PORT")
    clean_config_env.setenv("HPH_SEND_TIMEOUT", "not-a-float")
    with pytest.raises(ValueError):
        importlib.reload(server_config)

    clean_config_env.delenv("HPH_SEND_TIMEOUT")
    clean_config_env.setenv("HPH_UDP_REQUIRE_AUTH", "maybe")
    with pytest.raises(ValueError):
        importlib.reload(server_config)


# ---------------------------------------------------------------------------
# client.config
# ---------------------------------------------------------------------------

def test_client_config_defaults(clean_config_env):
    cfg = importlib.reload(client_config)

    assert cfg.SERVER_HOST == "127.0.0.1"
    assert cfg.TCP_PORT == 8888
    assert cfg.UDP_PORT_VOICE == 9999
    assert cfg.UDP_PORT == 9999
    assert cfg.UDP_PORT_VIDEO == 10000
    assert cfg.GATEWAY_PORT == 8765
    assert cfg.WS_PORT == 8765
    assert cfg.TLS_ENABLED is False
    assert cfg.TLS_CAFILE == ""
    assert cfg.TLS_INSECURE is False
    assert cfg.APP_NAME == "HPH Meeting – Client"


def test_client_config_env_overrides(clean_config_env: pytest.MonkeyPatch):
    mp = clean_config_env
    mp.setenv("HPH_SERVER_HOST", "10.0.0.5")
    mp.setenv("HPH_TCP_PORT", "9001")
    mp.setenv("HPH_UDP_PORT_VOICE", "9002")
    mp.setenv("HPH_UDP_PORT_VIDEO", "9003")
    mp.setenv("HPH_GATEWAY_PORT", "9004")
    mp.setenv("HPH_TLS_ENABLED", "yes")
    mp.setenv("HPH_TLS_CAFILE", "/tmp/ca.pem")
    mp.setenv("HPH_TLS_INSECURE", "1")

    cfg = importlib.reload(client_config)

    assert cfg.SERVER_HOST == "10.0.0.5"
    assert cfg.TCP_PORT == 9001
    assert cfg.UDP_PORT_VOICE == 9002
    assert cfg.UDP_PORT == 9002
    assert cfg.UDP_PORT_VIDEO == 9003
    assert cfg.GATEWAY_PORT == 9004
    assert cfg.WS_PORT == 9004
    assert cfg.TLS_ENABLED is True
    assert cfg.TLS_CAFILE == "/tmp/ca.pem"
    assert cfg.TLS_INSECURE is True
    assert cfg.APP_NAME == "HPH Meeting – Client"


def test_client_config_empty_strings_and_invalid_int(clean_config_env: pytest.MonkeyPatch):
    for key in CLIENT_ENV_KEYS:
        clean_config_env.setenv(key, "")

    cfg = importlib.reload(client_config)
    assert cfg.SERVER_HOST == "127.0.0.1"
    assert cfg.TCP_PORT == 8888
    assert cfg.TLS_ENABLED is False
    assert cfg.TLS_INSECURE is False

    clean_config_env.setenv("HPH_TCP_PORT", "bad")
    with pytest.raises(ValueError):
        importlib.reload(client_config)


# ---------------------------------------------------------------------------
# server.auth: no auto-seeding & HPH_USERS_DB
# ---------------------------------------------------------------------------

def test_fresh_user_store_starts_empty(tmp_path: Path):
    db_path = tmp_path / "fresh_users.json"
    store = server_auth.UserStore(db_path)

    assert store.data["users"] == {}
    assert store.exists("test") is False


def test_fresh_auth_import_subprocess_does_not_seed_test_user(tmp_path: Path):
    db_path = tmp_path / "subproc_users.json"
    env = os.environ.copy()
    env["HPH_USERS_DB"] = str(db_path)

    code = (
        "import json, server.auth as a; "
        "print(json.dumps({"
        "'users': list(a._store.data['users'].keys()), "
        "'has_test': a._store.exists('test'), "
        "'db_path': str(a._store.path)"
        "}))"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(PROJECT_ROOT),
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    info = json.loads(proc.stdout.strip())
    assert info["users"] == []
    assert info["has_test"] is False
    assert Path(info["db_path"]).resolve() == db_path.resolve()
    assert not db_path.exists()


# ---------------------------------------------------------------------------
# server.auth: UserStore thread safety & PBKDF2 outside lock
# ---------------------------------------------------------------------------

def test_user_store_pbkdf2_runs_outside_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = server_auth.UserStore(tmp_path / "lock_test.json")
    started = threading.Event()
    release = threading.Event()
    orig_hash = server_auth.hash_password

    def slow_hash(password: str, salt=None):
        started.set()
        release.wait(timeout=2.0)
        return orig_hash(password, salt)

    monkeypatch.setattr(server_auth, "hash_password", slow_hash)

    result = {}

    def worker():
        result["ok"] = store.add_user("alice", "password123")

    t = threading.Thread(target=worker)
    t.start()
    try:
        assert started.wait(timeout=2.0)
        # If PBKDF2 ran inside self._lock, this exists() call on another thread would deadlock/block
        t0 = time.monotonic()
        assert store.exists("alice") is False
        elapsed = time.monotonic() - t0
        assert elapsed < 0.2
    finally:
        release.set()
        t.join(timeout=3.0)

    assert result.get("ok") is True
    assert store.exists("alice") is True


def test_user_store_concurrent_add_user_race(tmp_path: Path):
    store = server_auth.UserStore(tmp_path / "race_users.json")
    barrier = threading.Barrier(4)
    outcomes = []
    outcomes_lock = threading.Lock()

    def register(idx: int):
        barrier.wait()
        ok = store.add_user("shared_user", f"pw-{idx}")
        with outcomes_lock:
            outcomes.append((idx, ok))

    threads = [threading.Thread(target=register, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    winners = [idx for idx, ok in outcomes if ok]
    assert len(winners) == 1
    assert store.verify("shared_user", f"pw-{winners[0]}") is True


# ---------------------------------------------------------------------------
# server.auth: async_login_or_register offloads to worker thread
# ---------------------------------------------------------------------------

def test_async_login_or_register_runs_in_worker_thread_without_blocking_loop(
    monkeypatch: pytest.MonkeyPatch,
):
    async def scenario():
        main_tid = threading.get_ident()
        worker_tids = []
        orig_login = server_auth.login_or_register

        def wrapped_login(username: str, password: str):
            worker_tids.append(threading.get_ident())
            # Ensure enough duration that concurrent asyncio ticks run while blocked
            time.sleep(0.06)
            return orig_login(username, password)

        monkeypatch.setattr(server_auth, "login_or_register", wrapped_login)

        ticks = 0
        stop = False

        async def ticker():
            nonlocal ticks
            while not stop:
                await asyncio.sleep(0.01)
                ticks += 1

        tick_task = asyncio.create_task(ticker())
        try:
            ok1, msg1 = await server_auth.async_login_or_register("bob", "secret123")
            ok2, msg2 = await server_auth.async_login_or_register("bob", "secret123")
            ok3, msg3 = await server_auth.async_login_or_register("bob", "wrong")
        finally:
            stop = True
            await tick_task

        assert ok1 is True and "register" in msg1.lower()
        assert ok2 is True and "login" in msg2.lower()
        assert ok3 is False and "invalid" in msg3.lower()
        assert len(worker_tids) == 3
        assert all(tid != main_tid for tid in worker_tids)
        assert ticks >= 3

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# server.auth: verify_token & session thread safety
# ---------------------------------------------------------------------------

def test_verify_token_rejects_invalid_and_uses_compare_digest(monkeypatch: pytest.MonkeyPatch):
    token, key = server_auth.create_session("carol")
    assert isinstance(token, str) and len(token) > 0
    assert isinstance(key, bytes) and len(key) == 32

    compare_calls = []
    real_compare = server_auth.hmac.compare_digest

    def spy_compare(a, b):
        compare_calls.append((a, b))
        return real_compare(a, b)

    monkeypatch.setattr(server_auth.hmac, "compare_digest", spy_compare)

    assert server_auth.verify_token("carol", token) is True
    assert len(compare_calls) >= 1

    assert server_auth.verify_token("carol", "wrong-token") is False
    assert server_auth.verify_token("carol", "") is False
    assert server_auth.verify_token("carol", None) is False  # type: ignore[arg-type]
    assert server_auth.verify_token("carol", 12345) is False  # type: ignore[arg-type]
    assert server_auth.verify_token("unknown", token) is False

    server_auth.end_session("carol")
    assert server_auth.verify_token("carol", token) is False
    assert server_auth.get_session_key("carol") is None


def test_session_operations_thread_safe():
    errors = []

    def churn(worker_id: int):
        try:
            user = f"user-{worker_id}"
            for _ in range(100):
                tok, key = server_auth.create_session(user)
                assert server_auth.verify_token(user, tok) is True
                assert server_auth.get_session_key(user) == key
                server_auth.touch_session(user)
                server_auth.end_session(user)
                assert server_auth.verify_token(user, tok) is False
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=churn, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10.0)

    assert errors == []
