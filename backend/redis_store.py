"""Async StateStore abstraction with InMemory and Redis backends plus Pub/Sub."""
from __future__ import annotations

import asyncio
import hmac
import json
import time
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Optional

import redis.asyncio as aioredis

ROOMS_EVENTS_CHANNEL = "hph:events:rooms"
_ACTIVE_ROOMS_KEY = "hph:rooms:active"
_DEFAULT_SUBSCRIBER_QUEUE_SIZE = 256


def chat_channel(room: str) -> str:
    """Return the Pub/Sub channel name for chat events in `room`."""
    return f"hph:events:chat:{room}"


def _session_key(username: str) -> str:
    return f"hph:session:{username}"


def _room_users_key(room: str) -> str:
    return f"hph:room:{room}:users"


def _decode_str(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8")
    return str(value)


class StateStore(ABC):
    """Abstract async state & Pub/Sub backend for sessions, room presence, and events."""

    @abstractmethod
    async def ping(self) -> bool: ...

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def set_session(self, username: str, token: str, ttl_seconds: int = 3600) -> None: ...

    @abstractmethod
    async def verify_session(self, username: str, token: str) -> bool: ...

    @abstractmethod
    async def delete_session(self, username: str) -> None: ...

    @abstractmethod
    async def join_room(self, room: str, username: str) -> list[str]: ...

    @abstractmethod
    async def leave_room(self, room: str, username: str) -> list[str]: ...

    @abstractmethod
    async def get_room_users(self, room: str) -> list[str]: ...

    @abstractmethod
    async def get_active_rooms(self) -> dict[str, int]: ...

    @abstractmethod
    async def publish_event(self, channel: str, event: dict[str, Any]) -> None: ...

    @abstractmethod
    def subscribe(
        self, channel: str
    ) -> AbstractAsyncContextManager[AsyncIterator[dict[str, Any]]]: ...


class InMemoryStateStore(StateStore):
    """Single-process async StateStore with monotonic TTL sessions and bounded Pub/Sub fanout."""

    def __init__(self, *, max_queue_size: int = _DEFAULT_SUBSCRIBER_QUEUE_SIZE) -> None:
        self._lock = asyncio.Lock()
        self._sessions: dict[str, tuple[str, float]] = {}
        self._rooms: dict[str, set[str]] = {}
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = {}
        self._max_queue_size = max_queue_size

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        async with self._lock:
            for queues in self._subscribers.values():
                for queue in queues:
                    try:
                        queue.put_nowait(None)
                    except asyncio.QueueFull:
                        pass
            self._subscribers.clear()
            self._sessions.clear()
            self._rooms.clear()

    async def set_session(self, username: str, token: str, ttl_seconds: int = 3600) -> None:
        async with self._lock:
            if ttl_seconds <= 0:
                self._sessions.pop(username, None)
                return
            self._sessions[username] = (token, time.monotonic() + ttl_seconds)

    async def verify_session(self, username: str, token: str) -> bool:
        if not isinstance(token, str) or not token:
            return False
        async with self._lock:
            entry = self._sessions.get(username)
            if entry is None:
                return False
            stored_token, expires_at = entry
            if time.monotonic() >= expires_at:
                self._sessions.pop(username, None)
                return False
            return hmac.compare_digest(stored_token, token)

    async def delete_session(self, username: str) -> None:
        async with self._lock:
            self._sessions.pop(username, None)

    async def join_room(self, room: str, username: str) -> list[str]:
        async with self._lock:
            users = self._rooms.setdefault(room, set())
            users.add(username)
            return sorted(users)

    async def leave_room(self, room: str, username: str) -> list[str]:
        async with self._lock:
            users = self._rooms.get(room)
            if not users:
                return []
            users.discard(username)
            if not users:
                self._rooms.pop(room, None)
                return []
            return sorted(users)

    async def get_room_users(self, room: str) -> list[str]:
        async with self._lock:
            return sorted(self._rooms.get(room, set()))

    async def get_active_rooms(self) -> dict[str, int]:
        async with self._lock:
            return {room: len(users) for room, users in self._rooms.items() if users}

    async def publish_event(self, channel: str, event: dict[str, Any]) -> None:
        encoded = json.dumps(event)
        async with self._lock:
            queues = list(self._subscribers.get(channel, ()))
        for queue in queues:
            payload: dict[str, Any] = json.loads(encoded)
            if queue.full():
                # Drop oldest unread event so one slow subscriber never blocks fanout.
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                queue.put_nowait(payload)
            except asyncio.QueueFull:
                pass

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue(maxsize=self._max_queue_size)
        async with self._lock:
            self._subscribers.setdefault(channel, set()).add(queue)

        async def _events() -> AsyncIterator[dict[str, Any]]:
            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item

        try:
            yield _events()
        finally:
            async with self._lock:
                subs = self._subscribers.get(channel)
                if subs is not None:
                    subs.discard(queue)
                    if not subs:
                        self._subscribers.pop(channel, None)


class RedisStateStore(StateStore):
    """Redis-backed StateStore using redis.asyncio or an injected async client."""

    def __init__(self, redis_url: Optional[str] = None, client: Any = None) -> None:
        if client is not None:
            self._client: Any = client
        elif redis_url and redis_url.strip():
            self._client = aioredis.from_url(redis_url.strip(), decode_responses=True)
        else:
            raise ValueError("Either redis_url or client must be provided")

    async def ping(self) -> bool:
        return bool(await self._client.ping())

    async def close(self) -> None:
        aclose = getattr(self._client, "aclose", None)
        if callable(aclose):
            await aclose()
        else:
            await self._client.close()

    async def set_session(self, username: str, token: str, ttl_seconds: int = 3600) -> None:
        key = _session_key(username)
        if ttl_seconds <= 0:
            await self._client.delete(key)
            return
        await self._client.setex(key, ttl_seconds, token)

    async def verify_session(self, username: str, token: str) -> bool:
        if not isinstance(token, str) or not token:
            return False
        stored = await self._client.get(_session_key(username))
        if stored is None:
            return False
        stored_str = _decode_str(stored)
        if not stored_str:
            return False
        return hmac.compare_digest(stored_str, token)

    async def delete_session(self, username: str) -> None:
        await self._client.delete(_session_key(username))

    async def join_room(self, room: str, username: str) -> list[str]:
        room_key = _room_users_key(room)
        await self._client.sadd(room_key, username)
        await self._client.sadd(_ACTIVE_ROOMS_KEY, room)
        members = await self._client.smembers(room_key)
        return sorted(_decode_str(m) for m in members)

    async def leave_room(self, room: str, username: str) -> list[str]:
        room_key = _room_users_key(room)
        await self._client.srem(room_key, username)
        members = await self._client.smembers(room_key)
        users = sorted(_decode_str(m) for m in members)
        if not users:
            await self._client.srem(_ACTIVE_ROOMS_KEY, room)
        return users

    async def get_room_users(self, room: str) -> list[str]:
        members = await self._client.smembers(_room_users_key(room))
        return sorted(_decode_str(m) for m in members)

    async def get_active_rooms(self) -> dict[str, int]:
        raw_rooms = await self._client.smembers(_ACTIVE_ROOMS_KEY)
        active: dict[str, int] = {}
        for raw_room in raw_rooms:
            room = _decode_str(raw_room)
            count = int(await self._client.scard(_room_users_key(room)))
            if count > 0:
                active[room] = count
        return active

    async def publish_event(self, channel: str, event: dict[str, Any]) -> None:
        await self._client.publish(channel, json.dumps(event))

    @asynccontextmanager
    async def subscribe(self, channel: str) -> AsyncIterator[AsyncIterator[dict[str, Any]]]:
        pubsub = self._client.pubsub()
        await pubsub.subscribe(channel)

        async def _events() -> AsyncIterator[dict[str, Any]]:
            async for message in pubsub.listen():
                if not isinstance(message, dict) or message.get("type") != "message":
                    continue
                raw = message.get("data")
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8")
                if not isinstance(raw, str):
                    continue
                try:
                    parsed = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if isinstance(parsed, dict):
                    yield parsed

        try:
            yield _events()
        finally:
            try:
                await pubsub.unsubscribe(channel)
            finally:
                aclose = getattr(pubsub, "aclose", None)
                if callable(aclose):
                    await aclose()
                else:
                    await pubsub.close()


def create_state_store(redis_url: str = "") -> StateStore:
    """Create a RedisStateStore when `redis_url` is set, else an InMemoryStateStore."""
    cleaned = redis_url.strip()
    if cleaned:
        return RedisStateStore(redis_url=cleaned)
    return InMemoryStateStore()
