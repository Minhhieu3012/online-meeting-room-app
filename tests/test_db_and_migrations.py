"""Tests for backend settings, async SQLAlchemy models/repositories, and Alembic migrations."""
from __future__ import annotations

import asyncio
import configparser
import logging
import socket
import sqlite3
from pathlib import Path
from typing import List

import pytest
from alembic.config import Config

from alembic import command
from backend.db.models import ChatMessage, MeetingSession
from backend.db.repositories import (
    DuplicateResourceError,
    MessageRepository,
    RoomRepository,
    SessionRepository,
    UserRepository,
)
from backend.db.session import Database
from backend.settings import BackendSettings

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _sqlite_tables(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {row[0] for row in rows}


def _sqlite_indexes(db_path: Path) -> set[str]:
    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
        ).fetchall()
    return {row[0] for row in rows}


def test_backend_settings_defaults_and_ephemeral_secret(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    for key in (
        "HPH_DATABASE_URL",
        "HPH_REDIS_URL",
        "HPH_JWT_SECRET",
        "HPH_JWT_ALGORITHM",
        "HPH_JWT_EXPIRE_MINUTES",
        "HPH_API_HOST",
        "HPH_API_PORT",
        "HPH_LOG_JSON",
        "HPH_NODE_ID",
    ):
        monkeypatch.delenv(key, raising=False)

    with caplog.at_level(logging.WARNING, logger="backend.settings"):
        settings = BackendSettings.from_env()

    assert settings.database_url == "sqlite+aiosqlite:///./hph_meet.db"
    assert settings.redis_url == ""
    assert len(settings.jwt_secret) == 64  # 32-byte hex
    assert settings.jwt_algorithm == "HS256"
    assert settings.jwt_expire_minutes == 60
    assert settings.api_host == "0.0.0.0"
    assert settings.api_port == 8000
    assert settings.log_json is True
    assert settings.node_id.startswith(f"{socket.gethostname()}-")
    assert any("HPH_JWT_SECRET" in record.getMessage() for record in caplog.records)


def test_backend_settings_env_overrides(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("HPH_DATABASE_URL", "postgresql+asyncpg://user:pass@db:5432/hph")
    monkeypatch.setenv("HPH_REDIS_URL", "redis://redis:6379/0")
    monkeypatch.setenv("HPH_JWT_SECRET", "super-secret-key")
    monkeypatch.setenv("HPH_JWT_ALGORITHM", "HS512")
    monkeypatch.setenv("HPH_JWT_EXPIRE_MINUTES", "120")
    monkeypatch.setenv("HPH_API_HOST", "127.0.0.1")
    monkeypatch.setenv("HPH_API_PORT", "9001")
    monkeypatch.setenv("HPH_LOG_JSON", "false")
    monkeypatch.setenv("HPH_NODE_ID", "node-alpha-1")

    with caplog.at_level(logging.WARNING, logger="backend.settings"):
        settings = BackendSettings.from_env()

    assert settings.database_url == "postgresql+asyncpg://user:pass@db:5432/hph"
    assert settings.redis_url == "redis://redis:6379/0"
    assert settings.jwt_secret == "super-secret-key"
    assert settings.jwt_algorithm == "HS512"
    assert settings.jwt_expire_minutes == 120
    assert settings.api_host == "127.0.0.1"
    assert settings.api_port == 9001
    assert settings.log_json is False
    assert settings.node_id == "node-alpha-1"
    assert caplog.records == []


def test_alembic_ini_defines_path_separator() -> None:
    parser = configparser.ConfigParser()
    parser.read(PROJECT_ROOT / "alembic.ini", encoding="utf-8")
    assert parser.get("alembic", "path_separator", fallback=None) == "os"


def test_alembic_upgrade_downgrade_upgrade_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_file = tmp_path / "alembic_cycle.db"
    db_url = f"sqlite+aiosqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("HPH_DATABASE_URL", db_url)

    cfg = Config(str(PROJECT_ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(PROJECT_ROOT / "alembic"))

    expected_tables = {"users", "rooms", "chat_messages", "meeting_sessions"}

    command.upgrade(cfg, "head")
    tables_after_upgrade = _sqlite_tables(db_file)
    assert expected_tables.issubset(tables_after_upgrade)
    indexes = _sqlite_indexes(db_file)
    assert "ix_chat_messages_room_created" in indexes
    assert "ix_users_username" in indexes
    assert "ix_rooms_name" in indexes

    command.downgrade(cfg, "base")
    tables_after_downgrade = _sqlite_tables(db_file)
    assert expected_tables.isdisjoint(tables_after_downgrade)

    command.upgrade(cfg, "head")
    tables_after_reupgrade = _sqlite_tables(db_file)
    assert expected_tables.issubset(tables_after_reupgrade)

    # Confirm ORM repositories operate cleanly against the Alembic-created schema directly
    async def verify_migrated_schema() -> None:
        db = Database(db_url)
        try:
            async with db.session() as session:
                user = await UserRepository(session).create_user("migrated", "pw123456")
                room = await RoomRepository(session).create_room("lobby", created_by_id=user.id)
                msg = await MessageRepository(session).create_message(
                    room.id, user.id, user.username, "hi"
                )
                sess = await SessionRepository(session).record_join(
                    room.id, user.id, user.username
                )
                assert msg.id > 0 and sess.id > 0
        finally:
            await db.dispose()

    asyncio.run(verify_migrated_schema())


def test_database_ping_success_and_failure(tmp_path: Path) -> None:
    async def scenario() -> None:
        ok_db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'ping.db').as_posix()}")
        try:
            assert await ok_db.ping() is True
        finally:
            await ok_db.dispose()

        bad_path = tmp_path / "missing_dir" / "nested" / "nope.db"
        bad_db = Database(f"sqlite+aiosqlite:///{bad_path.as_posix()}")
        try:
            assert await bad_db.ping() is False
        finally:
            await bad_db.dispose()

    asyncio.run(scenario())


def test_user_repository_crud_duplicate_and_nonblocking_verify(tmp_path: Path) -> None:
    async def scenario() -> None:
        db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'users.db').as_posix()}")
        await db.create_tables()
        try:
            async with db.session() as session:
                repo = UserRepository(session)
                alice = await repo.create_user("alice", "s3cr3t!", email="alice@example.com")
                assert alice.id > 0
                assert alice.username == "alice"
                assert alice.email == "alice@example.com"
                assert alice.is_active is True
                assert alice.created_at is not None

                with pytest.raises(DuplicateResourceError):
                    await repo.create_user("alice", "another-pass")

                by_id = await repo.get_by_id(alice.id)
                assert by_id is not None and by_id.username == "alice"

                by_name = await repo.get_by_username("alice")
                assert by_name is not None and by_name.id == alice.id

            # Verify credentials in a fresh session while confirming event loop stays responsive
            async with db.session() as session:
                repo = UserRepository(session)
                ticks = 0
                done = asyncio.Event()

                async def heartbeat() -> None:
                    nonlocal ticks
                    while not done.is_set():
                        ticks += 1
                        await asyncio.sleep(0.005)

                hb = asyncio.create_task(heartbeat())
                try:
                    verified = await repo.verify_credentials("alice", "s3cr3t!")
                    wrong = await repo.verify_credentials("alice", "wrong-password")
                    missing = await repo.verify_credentials("nobody", "s3cr3t!")
                finally:
                    done.set()
                    await hb

                assert verified is not None and verified.username == "alice"
                assert wrong is None
                assert missing is None
                assert ticks >= 2  # event loop kept ticking during PBKDF2 in worker thread

                # Deactivated user must fail credential verification
                verified.is_active = False
                await session.flush()
                assert await repo.verify_credentials("alice", "s3cr3t!") is None
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_room_repository_pagination_duplicate_and_delete_cascade(tmp_path: Path) -> None:
    async def scenario() -> None:
        db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'rooms.db').as_posix()}")
        await db.create_tables()
        try:
            async with db.session() as session:
                users = UserRepository(session)
                rooms = RoomRepository(session)
                msgs = MessageRepository(session)
                sessions = SessionRepository(session)

                owner = await users.create_user("host", "password123")
                for name in ("charlie", "alpha", "bravo"):
                    await rooms.create_room(name, created_by_id=owner.id)

                with pytest.raises(DuplicateResourceError):
                    await rooms.create_room("alpha", created_by_id=owner.id)

                page1, total = await rooms.list_rooms(limit=2, offset=0)
                assert total == 3
                assert [r.name for r in page1] == ["alpha", "bravo"]

                page2, total2 = await rooms.list_rooms(limit=2, offset=2)
                assert total2 == 3
                assert [r.name for r in page2] == ["charlie"]

                alpha = await rooms.get_by_name("alpha")
                assert alpha is not None
                alpha_id = alpha.id

                await msgs.create_message(alpha_id, owner.id, owner.username, "hello room")
                await sessions.record_join(alpha_id, owner.id, owner.username)

            # Delete room and verify CASCADE removes child messages & sessions
            async with db.session() as session:
                rooms = RoomRepository(session)
                assert await rooms.delete_room("nonexistent") is False
                assert await rooms.delete_room("alpha") is True

            async with db.session() as session:
                from sqlalchemy import select

                remaining_msgs = (
                    await session.execute(
                        select(ChatMessage).where(ChatMessage.room_id == alpha_id)
                    )
                ).scalars().all()
                remaining_sessions = (
                    await session.execute(
                        select(MeetingSession).where(MeetingSession.room_id == alpha_id)
                    )
                ).scalars().all()
                assert remaining_msgs == []
                assert remaining_sessions == []
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_message_repository_cursor_pagination(tmp_path: Path) -> None:
    async def scenario() -> None:
        db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'messages.db').as_posix()}")
        await db.create_tables()
        try:
            async with db.session() as session:
                rooms = RoomRepository(session)
                msgs = MessageRepository(session)

                room = await rooms.create_room("general")
                created_ids: List[int] = []
                for idx in range(1, 6):
                    m = await msgs.create_message(room.id, None, "alice", f"msg-{idx}")
                    created_ids.append(m.id)

                latest_two = await msgs.list_messages(room.id, limit=2)
                assert [m.content for m in latest_two] == ["msg-4", "msg-5"]

                prev_two = await msgs.list_messages(room.id, limit=2, before_id=latest_two[0].id)
                assert [m.content for m in prev_two] == ["msg-2", "msg-3"]

                oldest = await msgs.list_messages(room.id, limit=2, before_id=prev_two[0].id)
                assert [m.content for m in oldest] == ["msg-1"]

                empty = await msgs.list_messages(room.id, limit=2, before_id=oldest[0].id)
                assert empty == []
        finally:
            await db.dispose()

    asyncio.run(scenario())


def test_session_repository_join_leave_and_close_open_sessions(tmp_path: Path) -> None:
    async def scenario() -> None:
        db = Database(f"sqlite+aiosqlite:///{(tmp_path / 'sessions.db').as_posix()}")
        await db.create_tables()
        try:
            async with db.session() as session:
                rooms = RoomRepository(session)
                sessions = SessionRepository(session)

                room_a = await rooms.create_room("room-a")
                room_b = await rooms.create_room("room-b")

                s1 = await sessions.record_join(room_a.id, None, "alice")
                assert s1.id > 0
                assert s1.joined_at is not None
                assert s1.left_at is None

                left = await sessions.record_leave(s1.id)
                assert left is not None and left.left_at is not None
                assert await sessions.record_leave(999_999) is None

                # Two open sessions for alice in room_a, plus one for bob and one in room_b
                a_open1 = await sessions.record_join(room_a.id, None, "alice")
                a_open2 = await sessions.record_join(room_a.id, None, "alice")
                bob_open = await sessions.record_join(room_a.id, None, "bob")
                other_room = await sessions.record_join(room_b.id, None, "alice")

                closed_count = await sessions.close_open_sessions(room_a.id, "alice")
                assert closed_count == 2
                assert a_open1.left_at is not None
                assert a_open2.left_at is not None
                assert bob_open.left_at is None
                assert other_room.left_at is None

                # Closing again is idempotent
                assert await sessions.close_open_sessions(room_a.id, "alice") == 0
        finally:
            await db.dispose()

    asyncio.run(scenario())
