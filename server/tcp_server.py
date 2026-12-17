import asyncio
import base64
import logging
import re
import ssl
from typing import Optional

from . import rooms as room_mgr
from . import tcp_state
from .auth import async_login_or_register, create_session, end_session, touch_session
from .protocol import read_any, send_msg
from .routing import broadcast_rooms_update, send_to_client, send_to_room, send_to_user
from .tcp_state import Client

logger = logging.getLogger("TCPServer")

USERNAME_RE = re.compile(r"^[A-Za-z0-9_.-]{3,20}$")
ROOM_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")
MAX_CHAT_LEN = 2000


async def _send_reply(
    client: Optional[Client],
    writer: asyncio.StreamWriter,
    obj: dict,
) -> bool:
    if client is not None:
        return await send_to_client(client, obj)
    try:
        if writer.is_closing():
            return False
        await send_msg(writer, obj)
        return True
    except Exception:
        return False


async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
    peer = writer.get_extra_info("peername")
    username: Optional[str] = None
    aes_key: Optional[bytes] = None
    client: Optional[Client] = None

    try:
        while True:
            msg = await read_any(reader, aes_key)
            if not isinstance(msg, dict):
                await _send_reply(
                    client,
                    writer,
                    {"ok": False, "type": "error", "error": "Invalid message format"},
                )
                continue

            t = msg.get("type")
            p = msg.get("payload")
            if p is None:
                p = {}
            if not isinstance(p, dict):
                await _send_reply(
                    client,
                    writer,
                    {"ok": False, "type": "error", "error": "Invalid payload"},
                )
                continue

            # Reject all commands except login/logout before authentication
            if username is None and t not in ("login", "logout"):
                await _send_reply(
                    client,
                    writer,
                    {"ok": False, "type": "error", "error": "Authentication required"},
                )
                continue

            # ===== LOGIN =====
            if t == "login":
                if username is not None:
                    await _send_reply(
                        client,
                        writer,
                        {"ok": False, "type": "error", "error": "Already logged in"},
                    )
                    continue

                req_user = p.get("username")
                password = p.get("password", "")

                if not isinstance(req_user, str) or not req_user:
                    await _send_reply(
                        client,
                        writer,
                        {"ok": False, "type": "error", "error": "Missing username"},
                    )
                    continue

                if not USERNAME_RE.fullmatch(req_user):
                    await _send_reply(
                        client,
                        writer,
                        {"ok": False, "type": "error", "error": "Invalid username"},
                    )
                    continue

                if not isinstance(password, str):
                    await _send_reply(
                        client,
                        writer,
                        {"ok": False, "type": "error", "error": "Invalid password"},
                    )
                    continue

                if req_user in tcp_state.clients:
                    await _send_reply(
                        client,
                        writer,
                        {"ok": False, "type": "error", "error": "Username in use"},
                    )
                    continue

                ok, message = await async_login_or_register(req_user, password)
                if not ok:
                    await _send_reply(
                        client,
                        writer,
                        {"ok": False, "type": "error", "error": message},
                    )
                    continue

                if req_user in tcp_state.clients:
                    await _send_reply(
                        client,
                        writer,
                        {"ok": False, "type": "error", "error": "Username in use"},
                    )
                    continue

                token, key = create_session(req_user)
                username = req_user
                aes_key = key
                client = Client(username=username, writer=writer, aes_key=aes_key)
                client.start_writer()
                tcp_state.clients[username] = client

                sent = await send_to_client(
                    client,
                    {
                        "ok": True,
                        "type": "login_ok",
                        "username": username,
                        "token": token,
                        "aes_key_b64": base64.b64encode(key).decode(),
                    },
                    encrypt=False,
                )
                if not sent:
                    break
                logger.info("[TCP] %s logged in from %s (%s)", username, peer, message)

            # ===== LOGOUT =====
            elif t == "logout":
                break

            # ===== ROOMS =====
            elif t == "create_room":
                r = p.get("room")
                if not isinstance(r, str) or not ROOM_RE.fullmatch(r):
                    await send_to_client(
                        client,
                        {"ok": False, "type": "error", "error": "Invalid room name"},
                    )
                    continue

                created = room_mgr.create_room(r)
                await send_to_client(
                    client,
                    {"ok": True, "type": "create_room_ok", "room": r},
                )
                if created:
                    await broadcast_rooms_update()

            elif t == "join_room":
                r = p.get("room")
                if not isinstance(r, str) or not ROOM_RE.fullmatch(r):
                    await send_to_client(
                        client,
                        {"ok": False, "type": "error", "error": "Invalid room name"},
                    )
                    continue

                already_in_same_room = client.room == r
                old_room, current_users = room_mgr.join_room(username, r)
                logger.debug("[TCP] %s joined room=%s (old_room=%s)", username, r, old_room)

                media_key = room_mgr.get_room_media_key(r)
                join_resp = {
                    "ok": True,
                    "id": msg.get("id"),
                    "type": "join_room_ok",
                    "room": r,
                    "users": current_users,
                }
                if media_key is not None:
                    join_resp["media_key_b64"] = base64.b64encode(media_key).decode()

                await send_to_client(client, join_resp)

                if old_room:
                    await send_to_room(
                        old_room,
                        {
                            "type": "participant_left",
                            "from": username,
                            "room": old_room,
                            "payload": {},
                        },
                        exclude=username,
                    )

                if not already_in_same_room:
                    await send_to_room(
                        r,
                        {
                            "type": "participant_joined",
                            "from": username,
                            "room": r,
                            "payload": {},
                        },
                        exclude=username,
                    )
                    await broadcast_rooms_update()

            elif t == "leave_room":
                old_room = room_mgr.leave_room(username)
                if old_room:
                    await send_to_room(
                        old_room,
                        {
                            "type": "participant_left",
                            "from": username,
                            "room": old_room,
                            "payload": {},
                        },
                        exclude=username,
                    )

                await send_to_client(
                    client,
                    {
                        "ok": True,
                        "id": msg.get("id"),
                        "type": "leave_room_ok",
                        "room": old_room,
                    },
                )
                if old_room:
                    await broadcast_rooms_update()

            elif t == "list_rooms":
                await send_to_client(
                    client,
                    {
                        "ok": True,
                        "type": "rooms",
                        "rooms": room_mgr.get_rooms_snapshot(),
                    },
                )

            # ===== CHAT / DM =====
            elif t == "chat":
                text = p.get("text")
                if not isinstance(text, str) or not text:
                    await send_to_client(
                        client,
                        {"ok": False, "type": "error", "error": "Invalid chat message"},
                    )
                    continue
                if len(text) > MAX_CHAT_LEN:
                    await send_to_client(
                        client,
                        {
                            "ok": False,
                            "type": "error",
                            "error": f"Message too long (max {MAX_CHAT_LEN} chars)",
                        },
                    )
                    continue

                r = client.room
                if not r:
                    await send_to_client(
                        client,
                        {"ok": False, "type": "error", "error": "Not in a room"},
                    )
                    continue

                await send_to_room(
                    r,
                    {
                        "type": "chat",
                        "from": username,
                        "payload": {"text": text},
                    },
                    exclude=username,
                )

            elif t == "dm":
                target = p.get("to")
                text = p.get("text")
                if not isinstance(target, str) or not USERNAME_RE.fullmatch(target):
                    await send_to_client(
                        client,
                        {"ok": False, "type": "error", "error": "Invalid recipient"},
                    )
                    continue
                if not isinstance(text, str) or not text:
                    await send_to_client(
                        client,
                        {"ok": False, "type": "error", "error": "Invalid message"},
                    )
                    continue
                if len(text) > MAX_CHAT_LEN:
                    await send_to_client(
                        client,
                        {
                            "ok": False,
                            "type": "error",
                            "error": f"Message too long (max {MAX_CHAT_LEN} chars)",
                        },
                    )
                    continue

                sent = await send_to_user(
                    target,
                    {
                        "type": "dm",
                        "from": username,
                        "payload": {"text": text},
                    },
                )
                if not sent:
                    await send_to_client(
                        client,
                        {"ok": False, "type": "error", "error": "User not found"},
                    )

            # ===== UDP REGISTER =====
            elif t == "udp_register":
                media = p.get("media")
                port = p.get("port")
                if (
                    media not in ("audio", "video")
                    or isinstance(port, bool)
                    or not isinstance(port, int)
                    or not (1 <= port <= 65535)
                ):
                    await send_to_client(
                        client,
                        {
                            "ok": False,
                            "type": "error",
                            "error": "Invalid udp_register payload",
                        },
                    )
                    continue

                ip = peer[0] if peer else None
                client.udp_endpoints[media] = (ip, port)
                await send_to_client(
                    client,
                    {"ok": True, "type": "udp_register_ok", "registered": media},
                )

            else:
                await send_to_client(
                    client,
                    {
                        "ok": False,
                        "type": "error",
                        "error": f"Unknown message type: {t}",
                    },
                )

            if username:
                touch_session(username)

    except (asyncio.IncompleteReadError, ConnectionResetError, BrokenPipeError):
        logger.debug("[TCP] Client disconnected: %s (%s)", username or "unauthenticated", peer)
    except ValueError as e:
        logger.warning("[TCP] Protocol error from %s (%s): %s", username or "unauthenticated", peer, e)
        await _send_reply(client, writer, {"ok": False, "type": "error", "error": str(e)})
    except asyncio.CancelledError:
        raise
    except Exception as e:
        logger.error("[TCP] Error %s: %s", peer, e)
    finally:
        try:
            if (
                username
                and tcp_state.clients.get(username)
                and tcp_state.clients[username].writer is writer
            ):
                old_room = room_mgr.leave_room(username)
                tcp_state.clients.pop(username, None)
                end_session(username)
                logger.info("[TCP] %s logged out", username)
                if old_room:
                    try:
                        await send_to_room(
                            old_room,
                            {
                                "type": "participant_left",
                                "from": username,
                                "room": old_room,
                                "payload": {},
                            },
                            exclude=username,
                        )
                        await broadcast_rooms_update()
                    except Exception:
                        pass
        finally:
            if client is not None:
                try:
                    await client.stop_writer(drain=True)
                except Exception:
                    pass
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


async def main(
    host: str = "0.0.0.0",
    port: int = 8888,
    ssl_context: Optional[ssl.SSLContext] = None,
):
    server = await asyncio.start_server(handle_client, host, port, ssl=ssl_context)
    tag = "[TCP+TLS]" if ssl_context is not None else "[TCP]"
    logger.info("%s Server on %s:%s", tag, host, port)
    async with server:
        await server.serve_forever()


if __name__ == "__main__":
    from server import config as config_server
    asyncio.run(main(config_server.SERVER_HOST, config_server.TCP_PORT))
