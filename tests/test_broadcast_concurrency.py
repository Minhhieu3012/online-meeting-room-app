"""Concurrency, backpressure, FIFO flush, and write-timeout tests for TCP routing."""
from __future__ import annotations

import asyncio
import json
import os
import struct
import time
from typing import List, Optional

import pytest

import server.config as server_config
import server.tcp_state as tcp_state
from server.routing import broadcast_rooms_update, send_to_client, send_to_room
from server.tcp_state import Client
from server.utils import aes_decrypt


class FakeStreamWriter:
    """Minimal asyncio.StreamWriter test double supporting stalled/slow drain()."""

    def __init__(
        self,
        *,
        stall_event: Optional[asyncio.Event] = None,
        drain_delay: float = 0.0,
    ) -> None:
        self.buffer = bytearray()
        self.stall_event = stall_event
        self.drain_delay = drain_delay
        self._closing = False
        self.close_calls = 0
        self.drain_started = asyncio.Event()
        self.drain_completed = asyncio.Event()
        self.drain_count = 0

    def write(self, data: bytes) -> None:
        self.buffer.extend(data)

    async def drain(self) -> None:
        self.drain_started.set()
        if self.stall_event is not None:
            await self.stall_event.wait()
        if self.drain_delay > 0:
            await asyncio.sleep(self.drain_delay)
        self.drain_count += 1
        self.drain_completed.set()

    def is_closing(self) -> bool:
        return self._closing

    def close(self) -> None:
        self._closing = True
        self.close_calls += 1

    async def wait_closed(self) -> None:
        return None


def _extract_raw_frames(buf: bytes) -> List[bytes]:
    frames: List[bytes] = []
    offset = 0
    while offset < len(buf):
        assert offset + 4 <= len(buf), "Truncated frame length header"
        (ln,) = struct.unpack("!I", buf[offset : offset + 4])
        offset += 4
        assert offset + ln <= len(buf), "Truncated frame body"
        frames.append(bytes(buf[offset : offset + ln]))
        offset += ln
    return frames


def _decode_plain_frames(buf: bytes) -> List[dict]:
    return [json.loads(frame.decode("utf-8")) for frame in _extract_raw_frames(buf)]


def test_send_to_room_no_head_of_line_blocking():
    async def scenario():
        stall = asyncio.Event()
        writer_a = FakeStreamWriter(stall_event=stall)
        writer_b = FakeStreamWriter()

        client_a = Client(username="alice", writer=writer_a, room="standup")
        client_b = Client(username="bob", writer=writer_b, room="standup")
        client_a.start_writer(send_timeout=5.0)
        client_b.start_writer(send_timeout=5.0)

        tcp_state.clients["alice"] = client_a
        tcp_state.clients["bob"] = client_b
        tcp_state.rooms["standup"] = {"alice", "bob"}

        try:
            t0 = time.monotonic()
            await send_to_room("standup", {"type": "chat", "text": "hi everyone"})
            dispatch_elapsed = time.monotonic() - t0

            await asyncio.wait_for(writer_b.drain_completed.wait(), timeout=0.1)
            delivery_elapsed = time.monotonic() - t0

            assert dispatch_elapsed < 0.1
            assert delivery_elapsed < 0.1
            assert _decode_plain_frames(bytes(writer_b.buffer)) == [
                {"type": "chat", "text": "hi everyone"}
            ]
            # Alice is still stalled in drain(), proving zero head-of-line blocking.
            assert not writer_a.drain_completed.is_set()
        finally:
            await client_a.stop_writer(drain=False)
            await client_b.stop_writer(drain=False)

    asyncio.run(scenario())


def test_send_to_room_fallback_without_writer_task_is_concurrent():
    async def scenario():
        stall = asyncio.Event()
        writer_a = FakeStreamWriter(stall_event=stall)
        writer_b = FakeStreamWriter()

        # Deliberately do NOT call start_writer() to exercise concurrent gather fallback.
        client_a = Client(username="alice", writer=writer_a, room="standup", send_timeout=0.3)
        client_b = Client(username="bob", writer=writer_b, room="standup", send_timeout=0.3)

        tcp_state.clients["alice"] = client_a
        tcp_state.clients["bob"] = client_b
        tcp_state.rooms["standup"] = {"alice", "bob"}

        t0 = time.monotonic()
        task = asyncio.create_task(send_to_room("standup", {"type": "chat", "text": "concurrent"}))
        try:
            await asyncio.wait_for(writer_b.drain_completed.wait(), timeout=0.1)
            assert (time.monotonic() - t0) < 0.1
            assert _decode_plain_frames(bytes(writer_b.buffer)) == [
                {"type": "chat", "text": "concurrent"}
            ]
            assert not writer_a.drain_completed.is_set()
        finally:
            stall.set()
            await task

    asyncio.run(scenario())


def test_broadcast_rooms_update_no_head_of_line_blocking():
    async def scenario():
        stall = asyncio.Event()
        writer_a = FakeStreamWriter(stall_event=stall)
        writer_b = FakeStreamWriter()
        writer_c = FakeStreamWriter()

        client_a = Client(username="lobby_slow", writer=writer_a, room=None)
        client_b = Client(username="lobby_fast", writer=writer_b, room=None)
        client_c = Client(username="in_room", writer=writer_c, room="alpha")

        client_a.start_writer(send_timeout=5.0)
        client_b.start_writer(send_timeout=5.0)
        client_c.start_writer(send_timeout=5.0)

        tcp_state.clients["lobby_slow"] = client_a
        tcp_state.clients["lobby_fast"] = client_b
        tcp_state.clients["in_room"] = client_c
        tcp_state.rooms["alpha"] = {"in_room"}

        try:
            t0 = time.monotonic()
            await broadcast_rooms_update()
            await asyncio.wait_for(writer_b.drain_completed.wait(), timeout=0.1)
            elapsed = time.monotonic() - t0

            assert elapsed < 0.1
            msgs = _decode_plain_frames(bytes(writer_b.buffer))
            assert len(msgs) == 1
            assert msgs[0] == {
                "ok": True,
                "type": "rooms",
                "rooms": [{"name": "alpha", "users": 1}],
            }
            assert not writer_a.drain_completed.is_set()
            assert len(writer_c.buffer) == 0
        finally:
            await client_a.stop_writer(drain=False)
            await client_b.stop_writer(drain=False)
            await client_c.stop_writer(drain=False)

    asyncio.run(scenario())


def test_bounded_queue_overflow_closes_slow_consumer_only():
    async def scenario():
        stall = asyncio.Event()
        writer_slow = FakeStreamWriter(stall_event=stall)
        writer_healthy = FakeStreamWriter()

        slow = Client(username="slow", writer=writer_slow, room="r1")
        healthy = Client(username="healthy", writer=writer_healthy, room="r1")
        slow.start_writer(max_queue_size=2, send_timeout=5.0)
        healthy.start_writer(max_queue_size=2, send_timeout=5.0)

        tcp_state.clients["slow"] = slow
        tcp_state.clients["healthy"] = healthy
        tcp_state.rooms["r1"] = {"slow", "healthy"}

        try:
            # Message 1 is pulled by slow's writer loop and blocks in drain().
            assert await send_to_client(slow, {"seq": 1}) is True
            await asyncio.wait_for(writer_slow.drain_started.wait(), timeout=0.2)

            # Messages 2 and 3 fill slow's bounded queue (maxsize=2).
            assert await send_to_client(slow, {"seq": 2}) is True
            assert await send_to_client(slow, {"seq": 3}) is True

            # Message 4 overflows the queue -> returns False and closes slow's writer.
            assert await send_to_client(slow, {"seq": 4}) is False
            assert writer_slow.is_closing() is True
            assert writer_slow.close_calls >= 1

            # Healthy peer in the same room remains completely unaffected.
            await send_to_room("r1", {"type": "chat", "text": "still alive"})
            await asyncio.wait_for(writer_healthy.drain_completed.wait(), timeout=0.2)
            assert _decode_plain_frames(bytes(writer_healthy.buffer)) == [
                {"type": "chat", "text": "still alive"}
            ]
            assert writer_healthy.is_closing() is False
        finally:
            await slow.stop_writer(drain=False)
            await healthy.stop_writer(drain=False)

    asyncio.run(scenario())


def test_stop_writer_drain_flushes_fifo_plaintext_then_encrypted():
    async def scenario():
        aes_key = os.urandom(32)
        writer = FakeStreamWriter(drain_delay=0.01)
        client = Client(username="alice", writer=writer, aes_key=aes_key)
        client.start_writer(max_queue_size=8, send_timeout=2.0)

        assert await send_to_client(client, {"type": "login_ok", "seq": 1}, encrypt=False) is True
        assert await send_to_client(client, {"type": "rooms", "seq": 2}, encrypt=True) is True
        assert await send_to_client(client, {"type": "chat", "seq": 3}) is True

        await client.stop_writer(drain=True, timeout=1.0)
        assert client.writer_task is None

        raw_frames = _extract_raw_frames(bytes(writer.buffer))
        assert len(raw_frames) == 3

        msg1 = json.loads(raw_frames[0].decode("utf-8"))
        msg2 = json.loads(aes_decrypt(raw_frames[1], aes_key).decode("utf-8"))
        msg3 = json.loads(aes_decrypt(raw_frames[2], aes_key).decode("utf-8"))
        assert msg1 == {"type": "login_ok", "seq": 1}
        assert msg2 == {"type": "rooms", "seq": 2}
        assert msg3 == {"type": "chat", "seq": 3}

    asyncio.run(scenario())


def test_stop_writer_handles_stalled_timeout_and_full_queue():
    async def scenario():
        # Case 1: drain=True hits timeout when writer is stalled
        stall1 = asyncio.Event()
        w1 = FakeStreamWriter(stall_event=stall1)
        c1 = Client(username="c1", writer=w1)
        c1.start_writer(max_queue_size=4, send_timeout=5.0)
        assert await send_to_client(c1, {"seq": 1}) is True
        await asyncio.wait_for(w1.drain_started.wait(), timeout=0.2)

        t0 = time.monotonic()
        await c1.stop_writer(drain=True, timeout=0.05)
        assert (time.monotonic() - t0) < 0.3
        assert c1.writer_task is None

        # Case 2: drain=True when queue is completely full cancels immediately
        stall2 = asyncio.Event()
        w2 = FakeStreamWriter(stall_event=stall2)
        c2 = Client(username="c2", writer=w2)
        c2.start_writer(max_queue_size=1, send_timeout=5.0)
        assert await send_to_client(c2, {"seq": 1}) is True
        await asyncio.wait_for(w2.drain_started.wait(), timeout=0.2)
        assert await send_to_client(c2, {"seq": 2}) is True  # queue now full (1/1)

        t1 = time.monotonic()
        await c2.stop_writer(drain=True, timeout=1.0)
        assert (time.monotonic() - t1) < 0.2
        assert c2.writer_task is None

    asyncio.run(scenario())


def test_per_write_send_timeout_disconnects_stalled_client():
    async def scenario():
        stall = asyncio.Event()
        writer = FakeStreamWriter(stall_event=stall)
        client = Client(username="stalled", writer=writer)
        task = client.start_writer(send_timeout=0.05)

        assert await send_to_client(client, {"type": "ping"}) is True

        # Writer loop should hit send_timeout, close writer, and exit cleanly.
        await asyncio.wait_for(task, timeout=0.5)
        assert task.done()
        assert writer.is_closing() is True
        assert writer.close_calls >= 1

        # Subsequent writes return False immediately without blocking.
        assert await send_to_client(client, {"type": "ping2"}) is False
        await client.stop_writer(drain=False)
        assert client.writer_task is None

    asyncio.run(scenario())


def test_start_writer_reads_runtime_config_defaults(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(server_config, "CLIENT_QUEUE_SIZE", 3, raising=False)
    monkeypatch.setattr(server_config, "SEND_TIMEOUT", 0.05, raising=False)

    async def scenario():
        stall = asyncio.Event()
        writer = FakeStreamWriter(stall_event=stall)
        client = Client(username="cfg_user", writer=writer)
        task = client.start_writer()
        try:
            assert client.send_queue is not None
            assert client.send_queue.maxsize == 3
            assert client.send_timeout == pytest.approx(0.05)

            assert await send_to_client(client, {"type": "ping"}) is True
            await asyncio.wait_for(task, timeout=0.5)
            assert writer.is_closing() is True
        finally:
            await client.stop_writer(drain=False)

    asyncio.run(scenario())
