import asyncio
import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Optional, Set, Tuple, Union

from . import auth as auth_server
from . import config as config_server

logger = logging.getLogger("UDPServer")

MAGIC = b"HPH1"  # 4 bytes
# Header: magic(4s) type(B) room_len(H) user_len(H) seq(I)
HDR_FMT = "!4sBHHI"
HDR_SIZE = struct.calcsize(HDR_FMT)

# Message types
MSG_VOICE = 1
MSG_VIDEO = 2
MSG_JOIN = 10
MSG_LEAVE = 11
MSG_KEEPALIVE = 12

UDP_SOCKET_BUF_BYTES = 512 * 1024

Address = Tuple[str, int]


@dataclass
class RateLimitConfig:
    max_pps: float
    burst_pkts: float
    max_bps: float
    burst_bytes: Optional[float] = None

    def __post_init__(self) -> None:
        if self.burst_bytes is None:
            ratio = (self.burst_pkts / self.max_pps) if self.max_pps > 0 else 1.0
            self.burst_bytes = max(self.max_bps * ratio, min(self.max_bps, 1500.0))


VOICE_DEFAULT_RATE_LIMIT = RateLimitConfig(
    max_pps=120,
    burst_pkts=40,
    max_bps=150_000,
)

VIDEO_DEFAULT_RATE_LIMIT = RateLimitConfig(
    max_pps=1500,
    burst_pkts=300,
    max_bps=2_000_000,
)

RateLimitSpec = Union[RateLimitConfig, Dict[str, Any], Tuple[float, ...], None]


def _coerce_rate_limit(spec: RateLimitSpec, default: RateLimitConfig) -> RateLimitConfig:
    if spec is None:
        return RateLimitConfig(
            max_pps=default.max_pps,
            burst_pkts=default.burst_pkts,
            max_bps=default.max_bps,
            burst_bytes=default.burst_bytes,
        )
    if isinstance(spec, RateLimitConfig):
        return spec
    if isinstance(spec, dict):
        return RateLimitConfig(
            max_pps=float(spec.get("max_pps", default.max_pps)),
            burst_pkts=float(spec.get("burst_pkts", default.burst_pkts)),
            max_bps=float(spec.get("max_bps", default.max_bps)),
            burst_bytes=spec.get("burst_bytes"),
        )
    if isinstance(spec, (tuple, list)):
        if len(spec) == 3:
            return RateLimitConfig(
                max_pps=float(spec[0]),
                burst_pkts=float(spec[1]),
                max_bps=float(spec[2]),
            )
        if len(spec) == 4:
            return RateLimitConfig(
                max_pps=float(spec[0]),
                burst_pkts=float(spec[1]),
                max_bps=float(spec[2]),
                burst_bytes=float(spec[3]),
            )
    raise ValueError(f"Unsupported rate limit specification: {spec!r}")


@dataclass
class _AddrBucket:
    pkt_tokens: float
    byte_tokens: float
    last_ts: float
    dropped: int = 0
    last_warn_ts: float = 0.0


class _UDPRateLimiter:
    """Non-blocking per-address token-bucket rate limiter (never sleeps)."""

    def __init__(
        self,
        config: RateLimitConfig,
        media_name: str,
        warn_interval: float = 5.0,
        idle_timeout: float = 20.0,
    ) -> None:
        self.config = config
        self.media_name = media_name
        self.warn_interval = warn_interval
        self.idle_timeout = idle_timeout
        self._buckets: Dict[Address, _AddrBucket] = {}
        self.total_dropped: int = 0

    def allow(self, addr: Address, nbytes: int, now: Optional[float] = None) -> bool:
        ts = time.monotonic() if now is None else now
        bucket = self._buckets.get(addr)
        if bucket is None:
            bucket = _AddrBucket(
                pkt_tokens=self.config.burst_pkts,
                byte_tokens=self.config.burst_bytes or self.config.max_bps,
                last_ts=ts,
            )
            self._buckets[addr] = bucket
        else:
            elapsed = max(0.0, ts - bucket.last_ts)
            bucket.last_ts = ts
            if self.config.max_pps > 0:
                bucket.pkt_tokens = min(
                    self.config.burst_pkts,
                    bucket.pkt_tokens + elapsed * self.config.max_pps,
                )
            if self.config.max_bps > 0:
                max_bytes = self.config.burst_bytes or self.config.max_bps
                bucket.byte_tokens = min(
                    max_bytes,
                    bucket.byte_tokens + elapsed * self.config.max_bps,
                )

        pkt_ok = self.config.max_pps <= 0 or bucket.pkt_tokens >= 1.0
        byte_ok = self.config.max_bps <= 0 or bucket.byte_tokens >= nbytes
        if pkt_ok and byte_ok:
            if self.config.max_pps > 0:
                bucket.pkt_tokens -= 1.0
            if self.config.max_bps > 0:
                bucket.byte_tokens -= nbytes
            return True

        bucket.dropped += 1
        self.total_dropped += 1
        if ts - bucket.last_warn_ts >= self.warn_interval:
            logger.warning(
                "[UDP:%s] Rate limit exceeded for %s (dropped=%d)",
                self.media_name,
                addr,
                bucket.dropped,
            )
            bucket.last_warn_ts = ts
        return False

    def gc(self, now: Optional[float] = None) -> None:
        ts = time.monotonic() if now is None else now
        stale = [
            addr
            for addr, bucket in self._buckets.items()
            if ts - bucket.last_ts > self.idle_timeout
        ]
        for addr in stale:
            self._buckets.pop(addr, None)


@dataclass
class RoomState:
    users: Dict[Address, str] = field(default_factory=dict)  # addr -> username
    last_seen: Dict[Address, float] = field(default_factory=dict)
    tokens: Dict[Address, str] = field(default_factory=dict)  # addr -> session token


class _UDPWorker:
    def __init__(
        self,
        host: str,
        port: int,
        media_type: int,
        max_pps: Optional[float] = None,
        burst_pkts: Optional[float] = None,
        max_bps: Optional[float] = None,
        burst_bytes: Optional[float] = None,
        rate_limit: RateLimitSpec = None,
        require_auth: Optional[bool] = None,
        token_validator: Optional[Callable[[str, str], bool]] = None,
    ) -> None:
        self.host = host
        self.media_type = media_type
        self.require_auth: bool = (
            bool(getattr(config_server, "UDP_REQUIRE_AUTH", True))
            if require_auth is None
            else bool(require_auth)
        )
        self.token_validator: Callable[[str, str], bool] = (
            token_validator if token_validator is not None else auth_server.verify_token
        )

        default_rl = (
            VOICE_DEFAULT_RATE_LIMIT
            if media_type == MSG_VOICE
            else VIDEO_DEFAULT_RATE_LIMIT
        )
        rl_cfg = _coerce_rate_limit(rate_limit, default_rl)
        if any(v is not None for v in (max_pps, burst_pkts, max_bps, burst_bytes)):
            rl_cfg = RateLimitConfig(
                max_pps=rl_cfg.max_pps if max_pps is None else float(max_pps),
                burst_pkts=rl_cfg.burst_pkts if burst_pkts is None else float(burst_pkts),
                max_bps=rl_cfg.max_bps if max_bps is None else float(max_bps),
                burst_bytes=burst_bytes,
            )

        self.rate_limiter = _UDPRateLimiter(rl_cfg, self.media_name)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
            try:
                self.sock.setsockopt(socket.SOL_SOCKET, opt, UDP_SOCKET_BUF_BYTES)
            except Exception:
                pass
        if hasattr(socket, "SIO_UDP_CONNRESET"):
            try:
                self.sock.ioctl(socket.SIO_UDP_CONNRESET, False)
            except OSError:
                pass
        self.sock.bind((host, port))
        self.port = self.sock.getsockname()[1]

        self.rooms: Dict[str, RoomState] = {}
        self.addr_room: Dict[Address, str] = {}
        self._alive = False
        self._thread: Optional[threading.Thread] = None

    @property
    def media_name(self) -> str:
        return "VOICE" if self.media_type == MSG_VOICE else "VIDEO"

    def start(self) -> None:
        self._alive = True
        self._thread = threading.Thread(
            target=self._serve,
            name=f"UDP-{self.media_name}",
            daemon=True,
        )
        self._thread.start()
        logger.info("[UDP] %s server listening on %s:%s", self.media_name, self.host, self.port)

    def stop(self) -> None:
        self._alive = False
        try:
            self.sock.close()
        except Exception:
            pass
        if self._thread and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(timeout=1.5)

    def _parse_packet(self, data: bytes):
        if len(data) < HDR_SIZE:
            return None
        magic, mtype, room_len, user_len, seq = struct.unpack(HDR_FMT, data[:HDR_SIZE])
        if magic != MAGIC:
            return None
        if room_len <= 0 or user_len <= 0:
            return None
        end_hdr = HDR_SIZE + room_len + user_len
        if end_hdr > len(data):
            return None
        off = HDR_SIZE
        try:
            room = data[off : off + room_len].decode("utf-8")
            off += room_len
            user = data[off : off + user_len].decode("utf-8")
            off += user_len
        except Exception:
            return None
        payload = data[off:]
        return mtype, room, user, seq, payload

    def _remove_addr_from_room(self, addr: Address, room: Optional[str] = None) -> None:
        target_room = room if room is not None else self.addr_room.get(addr)
        if not target_room:
            return
        rs = self.rooms.get(target_room)
        if rs is not None:
            rs.users.pop(addr, None)
            rs.last_seen.pop(addr, None)
            rs.tokens.pop(addr, None)
            if not rs.users:
                self.rooms.pop(target_room, None)
        if self.addr_room.get(addr) == target_room:
            self.addr_room.pop(addr, None)

    @staticmethod
    def _decode_token(payload: bytes) -> str:
        if not payload:
            return ""
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError:
            return ""

    def _broadcast(self, room: str, payload: bytes, exclude: Optional[Address] = None) -> None:
        state = self.rooms.get(room)
        if not state:
            return
        for addr in list(state.users.keys()):
            if exclude and addr == exclude:
                continue
            try:
                self.sock.sendto(payload, addr)
            except Exception:
                pass

    def _serve(self) -> None:
        self.sock.settimeout(1.0)
        last_gc = time.monotonic()
        while self._alive:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                self._gc()
                last_gc = time.monotonic()
                continue
            except ConnectionResetError:
                # Ignore Windows WSAECONNRESET from closed peer sockets
                continue
            except OSError as exc:
                if not self._alive or self.sock.fileno() == -1:
                    break
                logger.debug("[UDP:%s] recvfrom error: %s", self.media_name, exc)
                time.sleep(0.01)
                continue

            now_mono = time.monotonic()
            if now_mono - last_gc >= 5.0:
                self._gc()
                last_gc = now_mono

            if not self.rate_limiter.allow(addr, len(data), now=now_mono):
                continue

            parsed = self._parse_packet(data)
            if not parsed:
                continue
            mtype, room, user, seq, payload = parsed
            now = time.time()

            if mtype in (MSG_JOIN, MSG_KEEPALIVE):
                token = ""
                if self.require_auth:
                    token = self._decode_token(payload)
                    if not token or not self.token_validator(user, token):
                        continue
                prev_room = self.addr_room.get(addr)
                if prev_room and prev_room != room:
                    self._remove_addr_from_room(addr, prev_room)
                rs = self.rooms.setdefault(room, RoomState())
                rs.users[addr] = user
                rs.last_seen[addr] = now
                if self.require_auth:
                    rs.tokens[addr] = token
                self.addr_room[addr] = room
                continue

            if mtype == MSG_LEAVE:
                if self.require_auth:
                    rs = self.rooms.get(room)
                    if rs is None or addr not in rs.users or rs.users[addr] != user:
                        continue
                    token = self._decode_token(payload)
                    if not token:
                        continue
                    if not (self.token_validator(user, token) or token == rs.tokens.get(addr)):
                        continue
                self._remove_addr_from_room(addr, room)
                continue

            if mtype == self.media_type:
                rs = self.rooms.get(room)
                if rs is None or addr not in rs.users or rs.users[addr] != user:
                    continue
                if self.require_auth:
                    tok = rs.tokens.get(addr, "")
                    if not tok or not self.token_validator(user, tok):
                        self._remove_addr_from_room(addr, room)
                        continue
                rs.last_seen[addr] = now
                self._broadcast(room, data, exclude=addr)

    def _gc(self) -> None:
        now = time.time()
        for room, rs in list(self.rooms.items()):
            dead: Set[Address] = set()
            for addr, ts in list(rs.last_seen.items()):
                if now - ts > 20:
                    dead.add(addr)
            for addr in dead:
                rs.users.pop(addr, None)
                rs.last_seen.pop(addr, None)
                rs.tokens.pop(addr, None)
                if self.addr_room.get(addr) == room:
                    self.addr_room.pop(addr, None)
            if not rs.users:
                self.rooms.pop(room, None)
        self.rate_limiter.gc()


class UDPServer:
    """Run two UDP workers: one for VOICE, one for VIDEO.

    Backwards-compat params:
      - Some code instantiates UDPServer(host=..., port=PORT). We accept `port` and
        map it to voice port if explicit voice_port not given.
    """

    def __init__(
        self,
        host: Optional[str] = None,
        port: Optional[int] = None,
        voice_port: Optional[int] = None,
        video_port: Optional[int] = None,
        voice_rate_limit: RateLimitSpec = None,
        video_rate_limit: RateLimitSpec = None,
        require_auth: Optional[bool] = None,
        token_validator: Optional[Callable[[str, str], bool]] = None,
    ) -> None:
        host = host or getattr(config_server, "SERVER_HOST", "0.0.0.0")
        if voice_port is None:
            voice_port = (
                port
                if port is not None
                else getattr(config_server, "UDP_PORT_VOICE", 9999)
            )
        if video_port is None:
            video_port = getattr(config_server, "UDP_PORT_VIDEO", 10000)

        self.require_auth: bool = (
            bool(getattr(config_server, "UDP_REQUIRE_AUTH", True))
            if require_auth is None
            else bool(require_auth)
        )
        self.voice = _UDPWorker(
            host,
            int(voice_port),
            MSG_VOICE,
            rate_limit=voice_rate_limit,
            require_auth=self.require_auth,
            token_validator=token_validator,
        )
        self.video = _UDPWorker(
            host,
            int(video_port),
            MSG_VIDEO,
            rate_limit=video_rate_limit,
            require_auth=self.require_auth,
            token_validator=token_validator,
        )

    async def start(self) -> None:
        """Start workers and keep running until cancelled. Compatible with `await udp.start()`."""
        self.voice.start()
        self.video.start()
        try:
            while True:
                await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.stop()

    def stop(self) -> None:
        self.voice.stop()
        self.video.stop()


if __name__ == "__main__":
    srv = UDPServer()
    loop = asyncio.new_event_loop()
    try:
        loop.run_until_complete(srv.start())
    except KeyboardInterrupt:
        pass
    finally:
        srv.stop()
        loop.stop()
        loop.close()
