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
    """Serialize writes to a single client with write_lock and catch socket errors."""
    key = client.aes_key if encrypt is None else (client.aes_key if encrypt else None)
    try:
        async with client.write_lock:
            if client.writer.is_closing():
                return False
            await send_any(client.writer, obj, key)
        return True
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
    """Broadcast a message to all users in a room, optionally excluding one user."""
    members = list(tcp_state.rooms.get(room, ()))
    for u in members:
        if u == exclude:
            continue
        client = tcp_state.clients.get(u)
        if client is not None:
            await send_to_client(client, obj)


async def broadcast_rooms_update() -> None:
    """Push the latest rooms snapshot to all authenticated Lobby clients (room is None)."""
    payload = {
        "ok": True,
        "type": "rooms",
        "rooms": get_rooms_snapshot(),
    }
    lobby_clients = [c for c in list(tcp_state.clients.values()) if c.room is None]
    for client in lobby_clients:
        await send_to_client(client, payload)


async def relay_message(sender: str, msg: dict) -> None:
    """Relay a DM or room broadcast message."""
    to = msg.get("to")
    if to:
        await send_to_user(to, msg)
    else:
        client = tcp_state.clients.get(sender)
        if client is not None and client.room:
            await send_to_room(client.room, msg, exclude=sender)
