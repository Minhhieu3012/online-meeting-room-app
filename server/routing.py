import asyncio
import logging
from typing import Optional

from . import tcp_state
from .protocol import send_any
from .rooms import get_rooms_snapshot
from .tcp_state import Client

logger = logging.getLogger("Routing")


async def send_to_client(
    client: Client,
    obj: dict,
    *,
    encrypt: Optional[bool] = None,
) -> bool:
    """Enqueue to the client's writer task, or write directly with lock + timeout."""
    if client.writer_task is not None and not client.writer_task.done():
        return client.enqueue(obj, encrypt=encrypt)

    key = client.aes_key if encrypt is None else (client.aes_key if encrypt else None)
    timeout = client._resolve_send_timeout()
    try:
        async with client.write_lock:
            if client.writer.is_closing():
                return False
            await asyncio.wait_for(send_any(client.writer, obj, key), timeout=timeout)
        return True
    except asyncio.TimeoutError:
        logger.warning(
            "send_to_client timed out (%.2fs) for %s; closing writer",
            timeout,
            client.username,
        )
        client._close_writer()
        return False
    except Exception as exc:
        logger.debug("send_to_client failed for %s: %s", client.username, exc)
        return False


async def send_to_user(username: str, obj: dict) -> bool:
    """Send a message directly to a connected user."""
    client = tcp_state.clients.get(username)
    if client is None:
        return False
    return await send_to_client(client, obj)


async def send_to_room(room: str, obj: dict, exclude: Optional[str] = None) -> None:
    """Broadcast a message to all users in a room concurrently, optionally excluding one."""
    members = list(tcp_state.rooms.get(room, ()))
    targets = [
        client
        for u in members
        if u != exclude and (client := tcp_state.clients.get(u)) is not None
    ]
    if targets:
        await asyncio.gather(
            *(send_to_client(c, obj) for c in targets),
            return_exceptions=True,
        )


async def broadcast_rooms_update() -> None:
    """Push the latest rooms snapshot concurrently to all authenticated Lobby clients."""
    payload = {
        "ok": True,
        "type": "rooms",
        "rooms": get_rooms_snapshot(),
    }
    lobby_clients = [c for c in list(tcp_state.clients.values()) if c.room is None]
    if lobby_clients:
        await asyncio.gather(
            *(send_to_client(c, payload) for c in lobby_clients),
            return_exceptions=True,
        )


async def relay_message(sender: str, msg: dict) -> None:
    """Relay a DM or room broadcast message."""
    to = msg.get("to")
    if to:
        await send_to_user(to, msg)
    else:
        client = tcp_state.clients.get(sender)
        if client is not None and client.room:
            await send_to_room(client.room, msg, exclude=sender)
