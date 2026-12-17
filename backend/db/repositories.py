"""Async repositories for users, rooms, chat messages, and meeting sessions."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.db.models import ChatMessage, MeetingSession, Room, User
from server.utils import hash_password, verify_password


class DuplicateResourceError(Exception):
    """Raised when inserting a record that violates a uniqueness constraint."""


class UserRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_id(self, user_id: int) -> Optional[User]:
        return await self._session.get(User, user_id)

    async def get_by_username(self, username: str) -> Optional[User]:
        result = await self._session.execute(select(User).where(User.username == username))
        return result.scalar_one_or_none()

    async def create_user(
        self,
        username: str,
        password: str,
        email: Optional[str] = None,
    ) -> User:
        salt_hex, hash_hex = await asyncio.to_thread(hash_password, password)
        user = User(
            username=username,
            email=email,
            password_salt=salt_hex,
            password_hash=hash_hex,
        )
        try:
            # Savepoint isolates IntegrityError so callers can keep using the outer session.
            async with self._session.begin_nested():
                self._session.add(user)
                await self._session.flush()
        except IntegrityError as exc:
            raise DuplicateResourceError(f"User '{username}' already exists") from exc
        return user

    async def verify_credentials(self, username: str, password: str) -> Optional[User]:
        user = await self.get_by_username(username)
        if user is None or not user.is_active:
            return None
        valid = await asyncio.to_thread(
            verify_password, password, user.password_salt, user.password_hash
        )
        return user if valid else None


class RoomRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_by_name(self, name: str) -> Optional[Room]:
        result = await self._session.execute(select(Room).where(Room.name == name))
        return result.scalar_one_or_none()

    async def create_room(self, name: str, created_by_id: Optional[int] = None) -> Room:
        room = Room(name=name, created_by_id=created_by_id)
        try:
            async with self._session.begin_nested():
                self._session.add(room)
                await self._session.flush()
        except IntegrityError as exc:
            raise DuplicateResourceError(f"Room '{name}' already exists") from exc
        return room

    async def list_rooms(self, *, limit: int = 50, offset: int = 0) -> Tuple[List[Room], int]:
        total = int(
            (await self._session.execute(select(func.count()).select_from(Room))).scalar_one()
        )
        result = await self._session.execute(
            select(Room).order_by(Room.name.asc()).offset(offset).limit(limit)
        )
        return list(result.scalars().all()), total

    async def delete_room(self, name: str) -> bool:
        room = await self.get_by_name(name)
        if room is None:
            return False
        await self._session.delete(room)
        await self._session.flush()
        return True


class MessageRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create_message(
        self,
        room_id: int,
        sender_id: Optional[int],
        sender_username: str,
        content: str,
    ) -> ChatMessage:
        message = ChatMessage(
            room_id=room_id,
            sender_id=sender_id,
            sender_username=sender_username,
            content=content,
        )
        self._session.add(message)
        await self._session.flush()
        return message

    async def list_messages(
        self,
        room_id: int,
        *,
        limit: int = 50,
        before_id: Optional[int] = None,
    ) -> List[ChatMessage]:
        stmt = select(ChatMessage).where(ChatMessage.room_id == room_id)
        if before_id is not None:
            stmt = stmt.where(ChatMessage.id < before_id)
        stmt = stmt.order_by(ChatMessage.id.desc()).limit(limit)
        rows = list((await self._session.execute(stmt)).scalars().all())
        rows.reverse()
        return rows


class SessionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def record_join(
        self,
        room_id: int,
        user_id: Optional[int],
        username: str,
    ) -> MeetingSession:
        record = MeetingSession(room_id=room_id, user_id=user_id, username=username)
        self._session.add(record)
        await self._session.flush()
        return record

    async def record_leave(self, session_id: int) -> Optional[MeetingSession]:
        record = await self._session.get(MeetingSession, session_id)
        if record is None:
            return None
        record.left_at = datetime.now(timezone.utc)
        await self._session.flush()
        return record

    async def close_open_sessions(self, room_id: int, username: str) -> int:
        result = await self._session.execute(
            select(MeetingSession).where(
                MeetingSession.room_id == room_id,
                MeetingSession.username == username,
                MeetingSession.left_at.is_(None),
            )
        )
        open_records = list(result.scalars().all())
        now = datetime.now(timezone.utc)
        for record in open_records:
            record.left_at = now
        if open_records:
            await self._session.flush()
        return len(open_records)
