"""End-to-end and unit tests for the FastAPI Control Plane (auth, rooms, messages, ops)."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
import pytest
from httpx import ASGITransport

from backend.api.app import create_app
from backend.api.metrics import JsonLogFormatter, MetricsRegistry
from backend.api.security import TokenError, create_access_token, decode_access_token
from backend.db.models import ChatMessage
from backend.db.repositories import RoomRepository
from backend.db.session import Database
from backend.redis_store import ROOMS_EVENTS_CHANNEL, InMemoryStateStore, chat_channel
from backend.settings import BackendSettings

TEST_JWT_SECRET = "test-secret-key-with-at-least-32-bytes-length!"


def _make_settings(db_path: Path) -> BackendSettings:
    return BackendSettings(
        database_url=f"sqlite+aiosqlite:///{db_path.as_posix()}",
        redis_url="",
        jwt_secret=TEST_JWT_SECRET,
        jwt_algorithm="HS256",
        jwt_expire_minutes=60,
        log_json=True,
        node_id="api-test-node",
    )


async def _build_env(tmp_path: Path) -> tuple[BackendSettings, Database, InMemoryStateStore]:
    settings = _make_settings(tmp_path / "control_plane.db")
    db = Database(settings.database_url)
    await db.create_tables()
    store = InMemoryStateStore()
    return settings, db, store


async def _register_and_login(
    client: httpx.AsyncClient,
    username: str,
    password: str = "secret123",
    email: str | None = None,
) -> tuple[dict[str, Any], str]:
    payload: dict[str, Any] = {"username": username, "password": password}
    if email is not None:
        payload["email"] = email
    reg = await client.post("/api/v1/auth/register", json=payload)
    assert reg.status_code == 201, reg.text
    login = await client.post(
        "/api/v1/auth/login",
        json={"username": username, "password": password},
    )
    assert login.status_code == 200, login.text
    token = login.json()["access_token"]
    return reg.json(), token


def _auth_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Security & Metrics Unit Tests
# ---------------------------------------------------------------------------


def test_jwt_create_and_decode_roundtrip() -> None:
    token = create_access_token(
        42,
        "alice",
        secret=TEST_JWT_SECRET,
        algorithm="HS256",
        expire_minutes=30,
    )
    payload = decode_access_token(token, secret=TEST_JWT_SECRET, algorithm="HS256")
    assert payload["sub"] == "42"
    assert payload["username"] == "alice"
    assert payload["type"] == "access"
    assert payload["exp"] > payload["iat"]


def test_jwt_decode_rejects_expired_wrong_secret_and_wrong_type() -> None:
    expired = create_access_token(
        1,
        "alice",
        secret=TEST_JWT_SECRET,
        expire_minutes=-1,
    )
    with pytest.raises(TokenError):
        decode_access_token(expired, secret=TEST_JWT_SECRET)

    valid = create_access_token(1, "alice", secret=TEST_JWT_SECRET)
    with pytest.raises(TokenError):
        decode_access_token(valid, secret="wrong-secret-key-with-at-least-32-bytes!!")

    now = datetime.now(timezone.utc)
    refresh_like = jwt.encode(
        {
            "sub": "1",
            "username": "alice",
            "type": "refresh",
            "iat": int(now.timestamp()),
            "exp": int((now + timedelta(minutes=10)).timestamp()),
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )
    with pytest.raises(TokenError):
        decode_access_token(refresh_like, secret=TEST_JWT_SECRET)


def test_metrics_registry_and_json_log_formatter() -> None:
    registry = MetricsRegistry()
    registry.record_request("GET", "/health", 200, 0.015)
    registry.record_request("GET", "/health", 200, 0.025)
    registry.record_request("POST", "/api/v1/rooms", 201, 0.05)

    text = registry.render_prometheus(active_rooms=3)
    assert 'hph_http_requests_total{method="GET",path="/health",status="200"} 2' in text
    assert 'hph_http_requests_total{method="POST",path="/api/v1/rooms",status="201"} 1' in text
    assert "hph_http_request_duration_seconds_count 3" in text
    assert "hph_http_request_duration_seconds_sum " in text
    assert "hph_active_rooms 3" in text

    formatter = JsonLogFormatter()
    record = logging.LogRecord(
        name="hph.api",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="request completed",
        args=(),
        exc_info=None,
    )
    record.request_id = "req-123"
    record.method = "GET"
    record.path = "/health"
    record.status = 200
    record.duration_ms = 12.5
    parsed = json.loads(formatter.format(record))
    assert parsed["level"] == "INFO"
    assert parsed["logger"] == "hph.api"
    assert parsed["message"] == "request completed"
    assert parsed["request_id"] == "req-123"
    assert parsed["method"] == "GET"
    assert parsed["path"] == "/health"
    assert parsed["status"] == 200
    assert parsed["duration_ms"] == 12.5
    assert "timestamp" in parsed


# ---------------------------------------------------------------------------
# Auth API Tests
# ---------------------------------------------------------------------------


def test_auth_register_login_me_and_error_cases(tmp_path: Path) -> None:
    async def _run() -> None:
        settings, db, store = await _build_env(tmp_path)
        app = create_app(settings=settings, db=db, state_store=store)
        try:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                # Register 201
                reg = await client.post(
                    "/api/v1/auth/register",
                    json={"username": "alice", "password": "password123", "email": "a@example.com"},
                )
                assert reg.status_code == 201
                user_body = reg.json()
                assert user_body["username"] == "alice"
                assert user_body["email"] == "a@example.com"
                assert user_body["is_active"] is True
                assert "password" not in user_body
                assert "password_hash" not in user_body

                # Duplicate 409
                dup = await client.post(
                    "/api/v1/auth/register",
                    json={"username": "alice", "password": "password123"},
                )
                assert dup.status_code == 409

                # Invalid username 422
                bad = await client.post(
                    "/api/v1/auth/register",
                    json={"username": "a!", "password": "password123"},
                )
                assert bad.status_code == 422

                # Wrong password 401
                bad_login = await client.post(
                    "/api/v1/auth/login",
                    json={"username": "alice", "password": "wrong-password"},
                )
                assert bad_login.status_code == 401

                # Valid login 200
                login = await client.post(
                    "/api/v1/auth/login",
                    json={"username": "alice", "password": "password123"},
                )
                assert login.status_code == 200
                token_body = login.json()
                assert token_body["token_type"] == "bearer"
                assert token_body["expires_in"] == 3600
                token = token_body["access_token"]

                # /me with valid JWT -> 200
                me = await client.get("/api/v1/auth/me", headers=_auth_headers(token))
                assert me.status_code == 200
                assert me.json()["username"] == "alice"
                assert me.json()["id"] == user_body["id"]

                # /me without token -> 401
                no_tok = await client.get("/api/v1/auth/me")
                assert no_tok.status_code == 401

                # /me with invalid token -> 401
                bad_tok = await client.get("/api/v1/auth/me", headers=_auth_headers("not-a-jwt"))
                assert bad_tok.status_code == 401

                # /me with expired token -> 401
                expired_tok = create_access_token(
                    user_body["id"],
                    "alice",
                    secret=settings.jwt_secret,
                    expire_minutes=-5,
                )
                exp_res = await client.get("/api/v1/auth/me", headers=_auth_headers(expired_tok))
                assert exp_res.status_code == 401

                # /me for non-existent (deleted) user id -> 401
                ghost_tok = create_access_token(
                    999999,
                    "ghost",
                    secret=settings.jwt_secret,
                )
                ghost_res = await client.get("/api/v1/auth/me", headers=_auth_headers(ghost_tok))
                assert ghost_res.status_code == 401

                # /me for inactive user -> 401
                async with db.session() as sess:
                    from backend.db.models import User as UserModel

                    db_user = await sess.get(UserModel, user_body["id"])
                    assert db_user is not None
                    db_user.is_active = False
                inactive_res = await client.get("/api/v1/auth/me", headers=_auth_headers(token))
                assert inactive_res.status_code == 401
        finally:
            await store.close()
            await db.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Rooms API Tests
# ---------------------------------------------------------------------------


def test_rooms_crud_pagination_live_presence_and_ownership(tmp_path: Path) -> None:
    async def _run() -> None:
        settings, db, store = await _build_env(tmp_path)
        app = create_app(settings=settings, db=db, state_store=store)
        try:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                _, alice_token = await _register_and_login(client, "alice")
                _, bob_token = await _register_and_login(client, "bob")

                # Subscribe to ROOMS_EVENTS_CHANNEL before creating a room
                room_events: list[dict[str, Any]] = []

                async def _capture_room_event() -> None:
                    async with store.subscribe(ROOMS_EVENTS_CHANNEL) as events:
                        async for event in events:
                            room_events.append(event)
                            break

                sub_task = asyncio.create_task(_capture_room_event())
                await asyncio.sleep(0)

                # Create room 201
                r1 = await client.post(
                    "/api/v1/rooms",
                    json={"name": "alpha"},
                    headers=_auth_headers(alice_token),
                )
                assert r1.status_code == 201
                assert r1.json()["name"] == "alpha"
                assert r1.json()["active_users"] == 0

                await asyncio.wait_for(sub_task, timeout=2.0)
                assert len(room_events) == 1
                assert room_events[0]["room"] == "alpha"

                # Duplicate 409
                dup = await client.post(
                    "/api/v1/rooms",
                    json={"name": "alpha"},
                    headers=_auth_headers(alice_token),
                )
                assert dup.status_code == 409

                # Create 2 more rooms
                for name in ("beta", "gamma"):
                    res = await client.post(
                        "/api/v1/rooms",
                        json={"name": name},
                        headers=_auth_headers(alice_token),
                    )
                    assert res.status_code == 201

                # Join live users in state_store to test active_users enrichment
                await store.join_room("alpha", "alice")
                await store.join_room("alpha", "bob")
                await store.join_room("gamma", "alice")

                # List with pagination
                page1 = await client.get(
                    "/api/v1/rooms?limit=2&offset=0",
                    headers=_auth_headers(alice_token),
                )
                assert page1.status_code == 200
                body1 = page1.json()
                assert body1["total"] == 3
                assert body1["limit"] == 2
                assert body1["offset"] == 0
                assert [item["name"] for item in body1["items"]] == ["alpha", "beta"]
                assert body1["items"][0]["active_users"] == 2
                assert body1["items"][1]["active_users"] == 0

                page2 = await client.get(
                    "/api/v1/rooms?limit=2&offset=2",
                    headers=_auth_headers(alice_token),
                )
                assert page2.status_code == 200
                body2 = page2.json()
                assert [item["name"] for item in body2["items"]] == ["gamma"]
                assert body2["items"][0]["active_users"] == 1

                # Get by name 200 / 404
                got = await client.get("/api/v1/rooms/alpha", headers=_auth_headers(bob_token))
                assert got.status_code == 200
                assert got.json()["active_users"] == 2

                missing = await client.get("/api/v1/rooms/nope", headers=_auth_headers(bob_token))
                assert missing.status_code == 404

                # Delete missing room -> 404
                del_missing = await client.delete(
                    "/api/v1/rooms/nope",
                    headers=_auth_headers(alice_token),
                )
                assert del_missing.status_code == 404

                # Delete forbidden 403 for non-owner
                forbid = await client.delete(
                    "/api/v1/rooms/alpha",
                    headers=_auth_headers(bob_token),
                )
                assert forbid.status_code == 403

                # Delete 204 for owner
                deleted = await client.delete(
                    "/api/v1/rooms/alpha",
                    headers=_auth_headers(alice_token),
                )
                assert deleted.status_code == 204

                gone = await client.get("/api/v1/rooms/alpha", headers=_auth_headers(alice_token))
                assert gone.status_code == 404
        finally:
            await store.close()
            await db.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Messages API Tests
# ---------------------------------------------------------------------------


def test_messages_post_publishes_and_get_cursor_paginates(tmp_path: Path) -> None:
    async def _run() -> None:
        settings, db, store = await _build_env(tmp_path)
        app = create_app(settings=settings, db=db, state_store=store)
        try:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                _, token = await _register_and_login(client, "alice")
                headers = _auth_headers(token)

                create_room = await client.post("/api/v1/rooms", json={"name": "standup"}, headers=headers)
                assert create_room.status_code == 201

                # 404 on unknown room
                assert (
                    await client.post("/api/v1/rooms/ghost/messages", json={"content": "hi"}, headers=headers)
                ).status_code == 404
                assert (
                    await client.get("/api/v1/rooms/ghost/messages", headers=headers)
                ).status_code == 404

                # Subscribe to chat_channel("standup") to verify Pub/Sub event
                received: list[dict[str, Any]] = []

                async def _listen_chat() -> None:
                    async with store.subscribe(chat_channel("standup")) as events:
                        async for event in events:
                            received.append(event)
                            if len(received) == 5:
                                break

                listener = asyncio.create_task(_listen_chat())
                await asyncio.sleep(0)

                created_ids: list[int] = []
                for idx in range(1, 6):
                    res = await client.post(
                        "/api/v1/rooms/standup/messages",
                        json={"content": f"msg-{idx}"},
                        headers=headers,
                    )
                    assert res.status_code == 201
                    body = res.json()
                    assert body["sender_username"] == "alice"
                    assert body["content"] == f"msg-{idx}"
                    created_ids.append(body["id"])

                await asyncio.wait_for(listener, timeout=2.0)
                assert len(received) == 5
                assert received[0]["type"] == "chat"
                assert received[0]["room"] == "standup"
                assert received[0]["from"] == "alice"
                assert received[0]["payload"]["text"] == "msg-1"
                assert received[0]["message_id"] == created_ids[0]

                # Cursor pagination: limit=2 -> [msg-4, msg-5], next_before_id=id(msg-4)
                p1 = await client.get("/api/v1/rooms/standup/messages?limit=2", headers=headers)
                assert p1.status_code == 200
                b1 = p1.json()
                assert [m["content"] for m in b1["items"]] == ["msg-4", "msg-5"]
                assert b1["next_before_id"] == created_ids[3]

                # Next page: before_id=id(msg-4) -> [msg-2, msg-3], next_before_id=id(msg-2)
                p2 = await client.get(
                    f"/api/v1/rooms/standup/messages?limit=2&before_id={b1['next_before_id']}",
                    headers=headers,
                )
                assert p2.status_code == 200
                b2 = p2.json()
                assert [m["content"] for m in b2["items"]] == ["msg-2", "msg-3"]
                assert b2["next_before_id"] == created_ids[1]

                # Final page: before_id=id(msg-2) -> [msg-1], next_before_id=None
                p3 = await client.get(
                    f"/api/v1/rooms/standup/messages?limit=2&before_id={b2['next_before_id']}",
                    headers=headers,
                )
                assert p3.status_code == 200
                b3 = p3.json()
                assert [m["content"] for m in b3["items"]] == ["msg-1"]
                assert b3["next_before_id"] is None
        finally:
            await store.close()
            await db.dispose()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# Ops: /health, /ready, /metrics, /openapi.json, X-Request-ID, Lifespan
# ---------------------------------------------------------------------------


class _FailingPingDB(Database):
    async def ping(self) -> bool:
        return False


class _FailingPingStore(InMemoryStateStore):
    async def ping(self) -> bool:
        return False


def test_ops_health_ready_metrics_openapi_and_request_id(tmp_path: Path) -> None:
    async def _run() -> None:
        settings, db, store = await _build_env(tmp_path)
        await store.join_room("lobby", "alice")
        app = create_app(settings=settings, db=db, state_store=store)
        try:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                # /health + propagated X-Request-ID
                h1 = await client.get("/health", headers={"X-Request-ID": "trace-abc"})
                assert h1.status_code == 200
                assert h1.json() == {"status": "ok", "service": "hph-meet-api"}
                assert h1.headers["x-request-id"] == "trace-abc"

                # /health generates X-Request-ID when omitted
                h2 = await client.get("/health")
                assert h2.status_code == 200
                assert len(h2.headers["x-request-id"]) > 0

                # /ready healthy -> 200
                ready = await client.get("/ready")
                assert ready.status_code == 200
                assert ready.json() == {"status": "ok", "database": True, "redis": True}

                # Verify route template path is used in metrics (prevents label cardinality explosion)
                _, token = await _register_and_login(client, "alice")
                await client.get("/api/v1/rooms/missing-room-xyz", headers=_auth_headers(token))

                # /metrics Prometheus text format
                metrics = await client.get("/metrics")
                assert metrics.status_code == 200
                assert metrics.headers["content-type"].startswith("text/plain; version=0.0.4")
                assert 'hph_http_requests_total{method="GET",path="/health",status="200"} 2' in metrics.text
                assert 'hph_http_requests_total{method="GET",path="/api/v1/rooms/{name}",status="404"} 1' in metrics.text
                assert "missing-room-xyz" not in metrics.text
                assert "hph_active_rooms 1" in metrics.text

                # /openapi.json valid OpenAPI schema
                schema_res = await client.get("/openapi.json")
                assert schema_res.status_code == 200
                schema = schema_res.json()
                assert "openapi" in schema
                assert "/api/v1/auth/register" in schema["paths"]
                assert "/api/v1/rooms" in schema["paths"]
                assert "/api/v1/rooms/{name}/messages" in schema["paths"]
        finally:
            await store.close()
            await db.dispose()

    asyncio.run(_run())


def test_ready_returns_503_when_db_or_redis_unhealthy(tmp_path: Path) -> None:
    async def _run() -> None:
        settings = _make_settings(tmp_path / "degraded.db")

        # Case 1: DB ping False
        bad_db = _FailingPingDB(settings.database_url)
        good_store = InMemoryStateStore()
        app_bad_db = create_app(settings=settings, db=bad_db, state_store=good_store)
        try:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app_bad_db), base_url="http://test"
            ) as client:
                r = await client.get("/ready")
                assert r.status_code == 503
                assert r.json() == {"status": "degraded", "database": False, "redis": True}
        finally:
            await good_store.close()
            await bad_db.dispose()

        # Case 2: Redis ping False
        good_db = Database(settings.database_url)
        bad_store = _FailingPingStore()
        app_bad_redis = create_app(settings=settings, db=good_db, state_store=bad_store)
        try:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app_bad_redis), base_url="http://test"
            ) as client:
                r = await client.get("/ready")
                assert r.status_code == 503
                assert r.json() == {"status": "degraded", "database": True, "redis": False}
        finally:
            await bad_store.close()
            await good_db.dispose()

    asyncio.run(_run())


def test_lifespan_initializes_and_cleans_up_owned_resources(tmp_path: Path) -> None:
    async def _run() -> None:
        settings = _make_settings(tmp_path / "lifespan.db")
        app = create_app(settings=settings)
        async with app.router.lifespan_context(app):
            assert app.state.db is not None
            assert app.state.state_store is not None
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                res = await client.get("/ready")
                assert res.status_code == 200
                assert res.json() == {"status": "ok", "database": True, "redis": True}

    asyncio.run(_run())


class _CommitCheckingStateStore(InMemoryStateStore):
    def __init__(self, db: Database) -> None:
        super().__init__()
        self._db = db
        self.checks: list[tuple[str, bool]] = []

    async def publish_event(self, channel: str, payload: dict[str, Any]) -> None:
        async with self._db.session() as fresh_session:
            if channel == ROOMS_EVENTS_CHANNEL and payload.get("action") == "created":
                room = await RoomRepository(fresh_session).get_by_name(payload["room"])
                self.checks.append(("room_created", room is not None))
            elif channel == ROOMS_EVENTS_CHANNEL and payload.get("action") == "deleted":
                room = await RoomRepository(fresh_session).get_by_name(payload["room"])
                self.checks.append(("room_deleted", room is None))
            elif payload.get("type") == "chat":
                msg = await fresh_session.get(ChatMessage, payload["message_id"])
                self.checks.append(("message_created", msg is not None))
        await super().publish_event(channel, payload)


def test_events_published_only_after_db_commit(tmp_path: Path) -> None:
    async def _run() -> None:
        settings = _make_settings(tmp_path / "commit_order.db")
        db = Database(settings.database_url)
        await db.create_tables()
        store = _CommitCheckingStateStore(db)
        app = create_app(settings=settings, db=db, state_store=store)
        try:
            async with httpx.AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client:
                _, token = await _register_and_login(client, "alice")
                headers = _auth_headers(token)

                created = await client.post(
                    "/api/v1/rooms",
                    json={"name": "tx-room"},
                    headers=headers,
                )
                assert created.status_code == 201

                sent = await client.post(
                    "/api/v1/rooms/tx-room/messages",
                    json={"content": "hello committed world"},
                    headers=headers,
                )
                assert sent.status_code == 201

                deleted = await client.delete(
                    "/api/v1/rooms/tx-room",
                    headers=headers,
                )
                assert deleted.status_code == 204

                assert store.checks == [
                    ("room_created", True),
                    ("message_created", True),
                    ("room_deleted", True),
                ]
        finally:
            await store.close()
            await db.dispose()

    asyncio.run(_run())
