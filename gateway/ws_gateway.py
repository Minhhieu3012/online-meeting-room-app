import asyncio
import base64
import json
import logging
import socket
import ssl
from typing import Any, Dict, Optional

import websockets
from websockets.exceptions import ConnectionClosed

from server.protocol import read_msg as tcp_read_plain
from server.protocol import read_msg_secure as tcp_read_secure

# Reuse server protocol helpers for wire-format compatibility
from server.protocol import send_msg as tcp_send_plain
from server.protocol import send_msg_secure as tcp_send_secure

logger = logging.getLogger("GatewayWS")
logger.setLevel(logging.INFO)

CHANNEL_VOICE = 0x01
CHANNEL_VIDEO = 0x02


def _resolve_connect_host(host: str) -> str:
    return "127.0.0.1" if host in ("0.0.0.0", "::", "") else host


class _UDPRelayProtocol(asyncio.DatagramProtocol):
    """Forwards incoming UDP datagrams back to the WebSocket send queue with a 1-byte channel prefix."""

    def __init__(self, channel_byte: bytes, out_queue: asyncio.Queue) -> None:
        self.channel_byte = channel_byte
        self.out_queue = out_queue
        self.transport: Optional[asyncio.DatagramTransport] = None

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        self.transport = transport  # type: ignore[assignment]

    def datagram_received(self, data: bytes, addr: tuple) -> None:
        frame = self.channel_byte + data
        if self.out_queue.full():
            try:
                self.out_queue.get_nowait()
            except asyncio.QueueEmpty:
                pass
        try:
            self.out_queue.put_nowait(frame)
        except asyncio.QueueFull:
            pass

    def error_received(self, exc: Exception) -> None:
        logger.debug("UDP relay error on channel %r: %s", self.channel_byte, exc)

    def connection_lost(self, exc: Optional[Exception]) -> None:
        pass


class Gateway:
    """
    WebSocket ⇄ TCP/UDP gateway.

    - Text frames (`str`): JSON bridged to TCP using the length-prefixed protocol
      (plain JSON before `login_ok`; AES-256-GCM after `login_ok` using `aes_key_b64`).
    - Binary frames (`bytes`): 1-byte channel prefix + raw HPH1 UDP packet:
      - `0x01` = Voice (`udp_voice_port`)
      - `0x02` = Video (`udp_video_port`)
    """

    def __init__(
        self,
        tcp_host: str = "127.0.0.1",
        tcp_port: int = 8888,
        web_port: int = 8765,
        host: str = "0.0.0.0",
        udp_host: Optional[str] = None,
        udp_voice_port: int = 9999,
        udp_video_port: int = 10000,
        ssl_context: Optional[ssl.SSLContext] = None,
        tcp_ssl_context: Optional[ssl.SSLContext] = None,
    ) -> None:
        self.tcp_host = _resolve_connect_host(tcp_host)
        self.tcp_port = int(tcp_port)
        self.web_port = int(web_port)
        self.host = host
        self.udp_host = _resolve_connect_host(udp_host if udp_host is not None else self.tcp_host)
        self.udp_voice_port = int(udp_voice_port)
        self.udp_video_port = int(udp_video_port)
        self.ssl_context = ssl_context
        self.tcp_ssl_context = tcp_ssl_context
        self._server: Any = None

    async def _handle_ws(self, ws: Any) -> None:
        remote = getattr(ws, "remote_address", None)
        peer = f"{remote[0]}:{remote[1]}" if remote else "?"
        reader: asyncio.StreamReader
        writer: asyncio.StreamWriter
        try:
            reader, writer = await asyncio.open_connection(
                self.tcp_host,
                self.tcp_port,
                ssl=self.tcp_ssl_context,
                server_hostname=self.tcp_host if self.tcp_ssl_context else None,
            )
        except Exception as e:
            logger.error("TCP connect error from %s: %s", peer, e)
            try:
                await ws.close(code=1011, reason="TCP upstream unavailable")
            except Exception:
                pass
            return

        aes_key: Optional[bytes] = None
        authenticated = False
        udp_out_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=512)
        udp_transports: Dict[int, asyncio.DatagramTransport] = {}

        async def ensure_udp_transport(channel: int) -> asyncio.DatagramTransport:
            existing = udp_transports.get(channel)
            if existing is not None and not existing.is_closing():
                return existing
            loop = asyncio.get_running_loop()
            ch_byte = bytes([channel])
            transport, _ = await loop.create_datagram_endpoint(
                lambda: _UDPRelayProtocol(ch_byte, udp_out_queue),
                local_addr=("0.0.0.0", 0),
            )
            sock = transport.get_extra_info("socket")
            if sock is not None and hasattr(socket, "SIO_UDP_CONNRESET"):
                try:
                    sock.ioctl(socket.SIO_UDP_CONNRESET, False)
                except OSError:
                    pass
            udp_transports[channel] = transport
            return transport

        async def ws_to_upstream() -> None:
            try:
                async for message in ws:
                    if isinstance(message, (bytes, bytearray)):
                        if not authenticated:
                            logger.debug("Ignoring unauthenticated binary UDP frame from %s", peer)
                            continue
                        if len(message) < 2:
                            continue
                        channel = message[0]
                        payload = bytes(message[1:])
                        if channel == CHANNEL_VOICE:
                            tr = await ensure_udp_transport(CHANNEL_VOICE)
                            tr.sendto(payload, (self.udp_host, self.udp_voice_port))
                        elif channel == CHANNEL_VIDEO:
                            tr = await ensure_udp_transport(CHANNEL_VIDEO)
                            tr.sendto(payload, (self.udp_host, self.udp_video_port))
                        else:
                            logger.debug("Ignoring unknown binary channel 0x%02x from %s", channel, peer)
                        continue

                    try:
                        obj = json.loads(message)
                    except Exception:
                        await ws.send(json.dumps({"ok": False, "type": "error", "error": "Invalid JSON"}))
                        continue

                    if not isinstance(obj, dict):
                        await ws.send(json.dumps({"ok": False, "type": "error", "error": "Invalid JSON object"}))
                        continue

                    # Plaintext ONLY before aes_key is established; NEVER allow plain login after AES is active
                    try:
                        if aes_key is None:
                            await tcp_send_plain(writer, obj)
                        else:
                            await tcp_send_secure(writer, obj, aes_key)
                    except Exception as e:
                        logger.error("Upstream TCP send failed for %s: %s", peer, e)
                        try:
                            await ws.close(code=1011, reason="Upstream error")
                        except Exception:
                            pass
                        break
            except ConnectionClosed:
                return

        async def tcp_to_ws() -> None:
            nonlocal aes_key, authenticated
            while True:
                try:
                    if aes_key is None:
                        msg = await tcp_read_plain(reader)
                    else:
                        msg = await tcp_read_secure(reader, aes_key)
                except asyncio.IncompleteReadError:
                    logger.info("TCP closed by upstream for %s", peer)
                    try:
                        await ws.close(code=1011, reason="Upstream closed")
                    except Exception:
                        pass
                    break
                except Exception as e:
                    logger.error("Error reading from upstream for %s: %s", peer, e)
                    try:
                        await ws.close(code=1011, reason="Upstream error")
                    except Exception:
                        pass
                    break

                # Capture AES key after login_ok BEFORE forwarding login_ok to WS client
                if aes_key is None and isinstance(msg, dict) and msg.get("type") == "login_ok":
                    k = msg.get("aes_key_b64")
                    if k:
                        try:
                            aes_key = base64.b64decode(k)
                        except Exception:
                            logger.warning("Invalid AES key from upstream for %s", peer)
                            aes_key = None
                    if msg.get("ok") is True:
                        authenticated = True

                try:
                    await ws.send(json.dumps(msg))
                except Exception:
                    break

        async def udp_to_ws() -> None:
            while True:
                frame = await udp_out_queue.get()
                try:
                    await ws.send(frame)
                except Exception:
                    break

        tasks = {
            asyncio.create_task(ws_to_upstream(), name="gw_ws_to_upstream"),
            asyncio.create_task(tcp_to_ws(), name="gw_tcp_to_ws"),
            asyncio.create_task(udp_to_ws(), name="gw_udp_to_ws"),
        }
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                if not task.cancelled():
                    exc = task.exception()
                    if exc is not None:
                        logger.debug("Gateway task %s ended with %s", task.get_name(), exc)
        finally:
            remaining = [t for t in tasks if not t.done()]
            for task in remaining:
                task.cancel()
            if remaining:
                await asyncio.gather(*remaining, return_exceptions=True)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            for tr in udp_transports.values():
                try:
                    tr.close()
                except Exception:
                    pass

    async def start(self) -> None:
        scheme = "wss" if self.ssl_context is not None else "ws"
        logger.info(
            "Starting WebSocket Gateway (%s) on %s:%s -> TCP %s:%s, UDP %s:(voice=%s, video=%s)",
            scheme,
            self.host,
            self.web_port,
            self.tcp_host,
            self.tcp_port,
            self.udp_host,
            self.udp_voice_port,
            self.udp_video_port,
        )
        async with websockets.serve(
            self._handle_ws,
            self.host,
            self.web_port,
            ssl=self.ssl_context,
            ping_interval=20,
            ping_timeout=20,
            max_size=2**20,
        ) as server:
            self._server = server
            if server.sockets:
                self.web_port = server.sockets[0].getsockname()[1]
            try:
                await asyncio.Future()  # run forever until cancelled
            finally:
                self._server = None
