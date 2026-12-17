"""Horizontal multi-node real-time event synchronization over StateStore Pub/Sub."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Optional

from backend.redis_store import ROOMS_EVENTS_CHANNEL, StateStore, chat_channel

logger = logging.getLogger("RealtimeBridge")


class MultiNodeEventBridge:
    """Bridges chat and room-list events across server nodes without self-echo."""

    def __init__(
        self,
        store: StateStore,
        node_id: str,
        on_chat: Callable[[str, dict[str, Any]], Awaitable[None]],
        on_rooms_update: Optional[Callable[[dict[str, Any]], Awaitable[None]]] = None,
    ) -> None:
        self._store = store
        self.node_id = node_id
        self._on_chat = on_chat
        self._on_rooms_update = on_rooms_update
        self._room_tasks: dict[str, asyncio.Task[None]] = {}
        self._rooms_task: Optional[asyncio.Task[None]] = None

    async def publish_chat(
        self,
        room: str,
        sender: str,
        text: str,
        *,
        message_id: Optional[int] = None,
    ) -> None:
        event: dict[str, Any] = {
            "origin_node": self.node_id,
            "type": "chat",
            "room": room,
            "from": sender,
            "payload": {"text": text},
            "message_id": message_id,
        }
        await self._store.publish_event(chat_channel(room), event)

    async def publish_rooms_update(self, rooms: list[dict[str, Any]]) -> None:
        event: dict[str, Any] = {
            "origin_node": self.node_id,
            "type": "rooms",
            "rooms": rooms,
        }
        await self._store.publish_event(ROOMS_EVENTS_CHANNEL, event)

    async def watch_room(self, room: str) -> None:
        existing = self._room_tasks.get(room)
        if existing is not None and not existing.done():
            return
        ready = asyncio.Event()
        task = asyncio.create_task(
            self._watch_room_loop(room, ready),
            name=f"bridge-room-{self.node_id}-{room}",
        )
        self._room_tasks[room] = task
        await ready.wait()

    async def unwatch_room(self, room: str) -> None:
        task = self._room_tasks.pop(room, None)
        if task is None:
            return
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def start_rooms_watcher(self) -> None:
        if self._on_rooms_update is None:
            return
        if self._rooms_task is not None and not self._rooms_task.done():
            return
        ready = asyncio.Event()
        self._rooms_task = asyncio.create_task(
            self._watch_rooms_loop(ready),
            name=f"bridge-rooms-{self.node_id}",
        )
        await ready.wait()

    async def stop(self) -> None:
        tasks: list[asyncio.Task[None]] = list(self._room_tasks.values())
        self._room_tasks.clear()
        if self._rooms_task is not None:
            tasks.append(self._rooms_task)
            self._rooms_task = None
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _watch_room_loop(self, room: str, ready: asyncio.Event) -> None:
        try:
            async with self._store.subscribe(chat_channel(room)) as events:
                ready.set()
                async for event in events:
                    if event.get("origin_node") == self.node_id:
                        continue
                    try:
                        await self._on_chat(room, event)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("on_chat handler failed for room %s", room)
        except asyncio.CancelledError:
            raise
        finally:
            ready.set()
            if self._room_tasks.get(room) is asyncio.current_task():
                self._room_tasks.pop(room, None)

    async def _watch_rooms_loop(self, ready: asyncio.Event) -> None:
        callback = self._on_rooms_update
        if callback is None:
            ready.set()
            return
        try:
            async with self._store.subscribe(ROOMS_EVENTS_CHANNEL) as events:
                ready.set()
                async for event in events:
                    if event.get("origin_node") == self.node_id:
                        continue
                    try:
                        await callback(event)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("on_rooms_update handler failed")
        except asyncio.CancelledError:
            raise
        finally:
            ready.set()
            if self._rooms_task is asyncio.current_task():
                self._rooms_task = None
