"""Tests for StateStore (InMemory & Redis) and MultiNodeEventBridge Pub/Sub sync."""
from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest

import backend.redis_store as redis_store
from backend.realtime_bridge import MultiNodeEventBridge
from backend.redis_store import (
    ROOMS_EVENTS_CHANNEL,
    InMemoryStateStore,
    RedisStateStore,
    chat_channel,
    create_state_store,
)


class FakePubSub:
    """Minimal in-process async PubSub matching redis.asyncio.client.PubSub."""

    def __init__(self, redis_client: FakeAsyncRedis) -> None:
        self._redis = redis_client
        self._queue: asyncio.Queue[dict[str, Any] | None] = asyncio.Queue()
        self.subscribed_channels: list[str] = []
        self.unsubscribed_channels: list[str] = []
        self.closed = False

    async def subscribe(self, *channels: str) -> None:
        for channel in channels:
            self.subscribed_channels.append(channel)
            self._redis._pubsub_channels.setdefault(channel, set()).add(self._queue)
            await self._queue.put(
                {"type": "subscribe", "channel": channel, "data": len(self.subscribed_channels)}
            )

    async def unsubscribe(self, *channels: str) -> None:
        for channel in channels:
            self.unsubscribed_channels.append(channel)
            subs = self._redis._pubsub_channels.get(channel)
            if subs is not None:
                subs.discard(self._queue)
                if not subs:
                    del self._redis._pubsub_channels[channel]

    async def listen(self) -> AsyncIterator[dict[str, Any]]:
        while True:
            msg = await self._queue.get()
            if msg is None:
                break
            yield msg

    async def aclose(self) -> None:
        self.closed = True
        self._queue.put_nowait(None)


class FakeAsyncRedis:
    """Lightweight in-process async Redis double verifying exact keys & commands."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.ttls: dict[str, int] = {}
        self.sets: dict[str, set[str]] = {}
        self._pubsub_channels: dict[str, set[asyncio.Queue[dict[str, Any] | None]]] = {}
        self.created_pubsubs: list[FakePubSub] = []
        self.closed = False

    async def ping(self) -> bool:
        return True

    async def setex(self, key: str, ttl: int, value: str) -> bool:
        self.kv[key] = value
        self.ttls[key] = ttl
        return True

    async def get(self, key: str) -> str | None:
        return self.kv.get(key)

    async def delete(self, *keys: str) -> int:
        removed = 0
        for key in keys:
            if key in self.kv:
                del self.kv[key]
                self.ttls.pop(key, None)
                removed += 1
        return removed

    async def sadd(self, key: str, *values: str) -> int:
        bucket = self.sets.setdefault(key, set())
        before = len(bucket)
        bucket.update(values)
        return len(bucket) - before

    async def srem(self, key: str, *values: str) -> int:
        bucket = self.sets.get(key)
        if not bucket:
            return 0
        before = len(bucket)
        bucket.difference_update(values)
        if not bucket:
            del self.sets[key]
        return before - len(bucket)

    async def smembers(self, key: str) -> set[str]:
        return set(self.sets.get(key, set()))

    async def scard(self, key: str) -> int:
        return len(self.sets.get(key, set()))

    async def publish(self, channel: str, message: str) -> int:
        subs = list(self._pubsub_channels.get(channel, ()))
        for queue in subs:
            await queue.put({"type": "message", "channel": channel, "data": message})
        return len(subs)

    def pubsub(self) -> FakePubSub:
        ps = FakePubSub(self)
        self.created_pubsubs.append(ps)
        return ps

    async def aclose(self) -> None:
        self.closed = True


def test_channels_and_factory() -> None:
    assert ROOMS_EVENTS_CHANNEL == "hph:events:rooms"
    assert chat_channel("alpha") == "hph:events:chat:alpha"

    assert isinstance(create_state_store(""), InMemoryStateStore)
    assert isinstance(create_state_store("   "), InMemoryStateStore)
    assert isinstance(create_state_store("redis://localhost:6379/0"), RedisStateStore)

    with pytest.raises(ValueError):
        RedisStateStore()


def test_in_memory_sessions_and_ttl(monkeypatch: pytest.MonkeyPatch) -> None:
    now = 1000.0
    monkeypatch.setattr(redis_store.time, "monotonic", lambda: now)

    async def scenario() -> None:
        nonlocal now
        store = InMemoryStateStore()
        assert await store.ping() is True

        await store.set_session("alice", "tok-123", ttl_seconds=60)
        assert await store.verify_session("alice", "tok-123") is True
        assert await store.verify_session("alice", "wrong-tok") is False
        assert await store.verify_session("alice", "") is False
        assert await store.verify_session("bob", "tok-123") is False

        # Advance past TTL -> expired and rejected
        now += 61.0
        assert await store.verify_session("alice", "tok-123") is False

        # Re-create and delete explicitly
        await store.set_session("alice", "tok-456", ttl_seconds=60)
        assert await store.verify_session("alice", "tok-456") is True
        await store.delete_session("alice")
        assert await store.verify_session("alice", "tok-456") is False

        # Non-positive TTL immediately clears session
        await store.set_session("alice", "tok-789", ttl_seconds=60)
        await store.set_session("alice", "tok-789", ttl_seconds=0)
        assert await store.verify_session("alice", "tok-789") is False

        await store.close()

    asyncio.run(scenario())


def test_in_memory_rooms_presence_and_cleanup() -> None:
    async def scenario() -> None:
        store = InMemoryStateStore()

        assert await store.get_room_users("standup") == []
        assert await store.get_active_rooms() == {}

        assert await store.join_room("standup", "charlie") == ["charlie"]
        assert await store.join_room("standup", "alice") == ["alice", "charlie"]
        assert await store.join_room("standup", "alice") == ["alice", "charlie"]
        assert await store.join_room("design", "bob") == ["bob"]

        assert await store.get_room_users("standup") == ["alice", "charlie"]
        assert await store.get_active_rooms() == {"standup": 2, "design": 1}

        assert await store.leave_room("standup", "alice") == ["charlie"]
        assert await store.get_active_rooms() == {"standup": 1, "design": 1}

        # Leaving last user removes room from active set
        assert await store.leave_room("standup", "charlie") == []
        assert await store.get_room_users("standup") == []
        assert await store.get_active_rooms() == {"design": 1}

        # Leaving unknown room or user is a clean no-op
        assert await store.leave_room("missing", "ghost") == []
        await store.close()

    asyncio.run(scenario())


def test_in_memory_pubsub_fanout_and_clean_unsubscribe() -> None:
    async def scenario() -> None:
        store = InMemoryStateStore()
        received_a: list[dict[str, Any]] = []
        received_b: list[dict[str, Any]] = []
        received_other: list[dict[str, Any]] = []
        channel = chat_channel("lobby")

        ready_a = asyncio.Event()
        ready_b = asyncio.Event()
        ready_other = asyncio.Event()

        async def consume(
            ch: str,
            bucket: list[dict[str, Any]],
            ready: asyncio.Event,
            expected: int,
        ) -> None:
            async with store.subscribe(ch) as events:
                ready.set()
                async for ev in events:
                    bucket.append(ev)
                    if len(bucket) >= expected:
                        break

        t_a = asyncio.create_task(consume(channel, received_a, ready_a, 2))
        t_b = asyncio.create_task(consume(channel, received_b, ready_b, 2))
        t_other = asyncio.create_task(consume(chat_channel("other"), received_other, ready_other, 1))

        await asyncio.gather(ready_a.wait(), ready_b.wait(), ready_other.wait())

        payload = {"type": "chat", "text": "hi"}
        await store.publish_event(channel, payload)
        payload["text"] = "mutated-after-publish"
        await store.publish_event(channel, {"type": "chat", "text": "bye"})

        await asyncio.wait_for(asyncio.gather(t_a, t_b), timeout=2.0)

        t_other.cancel()
        await asyncio.gather(t_other, return_exceptions=True)

        assert received_a == [
            {"type": "chat", "text": "hi"},
            {"type": "chat", "text": "bye"},
        ]
        assert received_b == received_a
        assert received_other == []
        # All subscribers unsubscribed cleanly with no leftover channels
        assert store._subscribers == {}
        await store.close()

    asyncio.run(scenario())


def test_redis_state_store_keys_sessions_rooms_and_pubsub() -> None:
    async def scenario() -> None:
        fake = FakeAsyncRedis()
        store = RedisStateStore(client=fake)

        assert await store.ping() is True

        # Sessions use exact key hph:session:{username}
        await store.set_session("alice", "secret-token", ttl_seconds=120)
        assert fake.kv["hph:session:alice"] == "secret-token"
        assert fake.ttls["hph:session:alice"] == 120
        assert await store.verify_session("alice", "secret-token") is True
        assert await store.verify_session("alice", "bad-token") is False
        assert await store.verify_session("alice", "") is False

        await store.delete_session("alice")
        assert "hph:session:alice" not in fake.kv
        assert await store.verify_session("alice", "secret-token") is False

        # Rooms use hph:room:{room}:users and hph:rooms:active
        assert await store.join_room("alpha", "bob") == ["bob"]
        assert await store.join_room("alpha", "alice") == ["alice", "bob"]
        assert fake.sets["hph:room:alpha:users"] == {"alice", "bob"}
        assert fake.sets["hph:rooms:active"] == {"alpha"}
        assert await store.get_room_users("alpha") == ["alice", "bob"]
        assert await store.get_active_rooms() == {"alpha": 2}

        assert await store.leave_room("alpha", "alice") == ["bob"]
        assert fake.sets["hph:rooms:active"] == {"alpha"}
        assert await store.leave_room("alpha", "bob") == []
        assert "hph:room:alpha:users" not in fake.sets
        assert "hph:rooms:active" not in fake.sets
        assert await store.get_active_rooms() == {}

        # Pub/Sub round-trip ignores subscribe frames and cleans up on exit
        channel = chat_channel("alpha")
        got: list[dict[str, Any]] = []
        ready = asyncio.Event()

        async def subscriber() -> None:
            async with store.subscribe(channel) as events:
                ready.set()
                async for ev in events:
                    got.append(ev)
                    break

        sub_task = asyncio.create_task(subscriber())
        await ready.wait()
        await store.publish_event(channel, {"origin_node": "node-1", "text": "hello"})
        await asyncio.wait_for(sub_task, timeout=2.0)

        assert got == [{"origin_node": "node-1", "text": "hello"}]
        assert len(fake.created_pubsubs) == 1
        assert fake.created_pubsubs[0].unsubscribed_channels == [channel]
        assert fake.created_pubsubs[0].closed is True

        await store.close()
        assert fake.closed is True

    asyncio.run(scenario())


def test_multi_node_event_bridge_delivers_remote_suppresses_self_echo_and_stops_cleanly() -> None:
    async def scenario() -> None:
        store = InMemoryStateStore()

        node_a_chats: list[tuple[str, dict[str, Any]]] = []
        node_b_chats: list[tuple[str, dict[str, Any]]] = []
        node_a_rooms: list[dict[str, Any]] = []
        node_b_rooms: list[dict[str, Any]] = []

        chat_delivered = asyncio.Event()
        rooms_delivered = asyncio.Event()

        async def on_chat_a(room: str, event: dict[str, Any]) -> None:
            node_a_chats.append((room, event))

        async def on_chat_b(room: str, event: dict[str, Any]) -> None:
            node_b_chats.append((room, event))
            chat_delivered.set()

        async def on_rooms_a(event: dict[str, Any]) -> None:
            node_a_rooms.append(event)

        async def on_rooms_b(event: dict[str, Any]) -> None:
            node_b_rooms.append(event)
            rooms_delivered.set()

        bridge_a = MultiNodeEventBridge(
            store=store,
            node_id="node-a",
            on_chat=on_chat_a,
            on_rooms_update=on_rooms_a,
        )
        bridge_b = MultiNodeEventBridge(
            store=store,
            node_id="node-b",
            on_chat=on_chat_b,
            on_rooms_update=on_rooms_b,
        )

        try:
            await bridge_a.watch_room("standup")
            await bridge_b.watch_room("standup")
            # Idempotent second call must not create duplicate delivery
            await bridge_b.watch_room("standup")

            await bridge_a.start_rooms_watcher()
            await bridge_b.start_rooms_watcher()

            await bridge_a.publish_chat("standup", "alice", "hello from A", message_id=42)
            await asyncio.wait_for(chat_delivered.wait(), timeout=2.0)

            await bridge_a.publish_rooms_update([{"room": "standup", "users": 2}])
            await asyncio.wait_for(rooms_delivered.wait(), timeout=2.0)

            # Give event loop a turn to ensure node-a never echoes to itself
            await asyncio.sleep(0.05)

            assert node_a_chats == []
            assert node_b_chats == [
                (
                    "standup",
                    {
                        "origin_node": "node-a",
                        "type": "chat",
                        "room": "standup",
                        "from": "alice",
                        "payload": {"text": "hello from A"},
                        "message_id": 42,
                    },
                )
            ]

            assert node_a_rooms == []
            assert node_b_rooms == [
                {
                    "origin_node": "node-a",
                    "type": "rooms",
                    "rooms": [{"room": "standup", "users": 2}],
                }
            ]

            # Unwatching stops delivery for that room
            await bridge_b.unwatch_room("standup")
            await bridge_a.publish_chat("standup", "alice", "after unwatch")
            await asyncio.sleep(0.05)
            assert len(node_b_chats) == 1
        finally:
            await bridge_a.stop()
            await bridge_b.stop()

        # No leaked subscriber queues after stop()
        assert store._subscribers == {}
        await store.close()

    asyncio.run(scenario())


def test_in_memory_bounded_queue_drops_oldest_for_slow_subscriber() -> None:
    async def scenario() -> None:
        store = InMemoryStateStore(max_queue_size=2)
        channel = chat_channel("busy")

        async with store.subscribe(channel) as events:
            for i in range(4):
                await store.publish_event(channel, {"seq": i})

            received = []
            async for ev in events:
                received.append(ev["seq"])
                if len(received) == 2:
                    break

        assert received == [2, 3]
        assert store._subscribers == {}
        await store.close()

    asyncio.run(scenario())


def test_multi_node_bridge_over_redis_store_ignores_malformed_and_cleans_up() -> None:
    async def scenario() -> None:
        fake = FakeAsyncRedis()
        store = RedisStateStore(client=fake)
        delivered_b: list[tuple[str, dict[str, Any]]] = []
        got_msg = asyncio.Event()

        async def on_chat_a(room: str, event: dict[str, Any]) -> None:
            raise AssertionError(f"node-a should not receive self-echo: {room} {event}")

        async def on_chat_b(room: str, event: dict[str, Any]) -> None:
            delivered_b.append((room, event))
            got_msg.set()

        bridge_a = MultiNodeEventBridge(store=store, node_id="node-a", on_chat=on_chat_a)
        bridge_b = MultiNodeEventBridge(store=store, node_id="node-b", on_chat=on_chat_b)

        try:
            # No-op when on_rooms_update is None
            await bridge_a.start_rooms_watcher()
            await bridge_a.watch_room("ops")
            await bridge_b.watch_room("ops")

            # Raw malformed JSON on channel is ignored cleanly
            await fake.publish(chat_channel("ops"), "{not-valid-json")
            await bridge_a.publish_chat("ops", "bob", "status ok")
            await asyncio.wait_for(got_msg.wait(), timeout=2.0)

            assert len(delivered_b) == 1
            assert delivered_b[0][1]["payload"] == {"text": "status ok"}
            assert delivered_b[0][1]["message_id"] is None
        finally:
            await bridge_a.stop()
            await bridge_b.stop()

        assert len(fake.created_pubsubs) == 2
        assert all(ps.closed and ps.unsubscribed_channels == [chat_channel("ops")] for ps in fake.created_pubsubs)
        await store.close()

    asyncio.run(scenario())
