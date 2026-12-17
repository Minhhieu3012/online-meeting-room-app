from __future__ import annotations

import socket
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from server.utils import AES_GCM_OVERHEAD, aes_decrypt, aes_encrypt

try:
    from multiprocessing import shared_memory
except Exception:
    shared_memory = None  # type: ignore[assignment]

try:
    import cv2
except Exception:
    cv2 = None

try:
    import numpy as _initial_np
except Exception:
    _initial_np = None

np = _initial_np

MAGIC = b"HPH1"
HDR_FMT = "!4sBHHI"  # magic, mtype, room_len, user_len, seq
HDR_SIZE = struct.calcsize(HDR_FMT)

MSG_VOICE = 1
MSG_VIDEO = 2
MSG_JOIN = 10
MSG_LEAVE = 11
MSG_KEEPALIVE = 12

# Video fragmentation protocol (MTU 1200B)
MTU_LIMIT = 1200
FRAG_FMT = "!IHH"  # frame_id (uint32), frag_idx (uint16), frag_total (uint16)
FRAG_HDR_SIZE = struct.calcsize(FRAG_FMT)  # 8 bytes
REASSEMBLY_TIMEOUT = 0.25
MAX_FRAME_BYTES = 90_000
KEEPALIVE_INTERVAL = 5.0
INITIAL_KEEPALIVE_DELAY = 0.5
UDP_SOCKET_BUF_BYTES = 512 * 1024

# Cross-process SharedMemory webcam relay (640x360 BGR + seqlock header/trailer)
SHARED_CAM_DEFAULT_NAME = "hph_meeting_shared_cam_v1"
SHARED_CAM_NAME = SHARED_CAM_DEFAULT_NAME
SHARED_FRAME_W = 640
SHARED_FRAME_H = 360
SHARED_FRAME_CHANNELS = 3
SHARED_FRAME_BYTES = SHARED_FRAME_W * SHARED_FRAME_H * SHARED_FRAME_CHANNELS  # 691,200
SHARED_HDR_FMT = "!QQHH4x"  # seq_start:u64, timestamp_ms:u64, width:u16, height:u16 + 4B pad = 24B
SHARED_HDR_SIZE = struct.calcsize(SHARED_HDR_FMT)  # 24
SHARED_TRL_FMT = "!Q"  # seq_end:u64 = 8B
SHARED_TRL_SIZE = struct.calcsize(SHARED_TRL_FMT)  # 8
SHARED_TRL_OFFSET = SHARED_HDR_SIZE + SHARED_FRAME_BYTES  # 691,224
SHARED_TOTAL_BYTES = SHARED_TRL_OFFSET + SHARED_TRL_SIZE  # 691,232
SHARED_FRESH_MS = 1000
SHARED_STALE_MS = 900
SHARED_DEAD_TIMEOUT = 1.5
WARMUP_MAX_FRAMES = 10


def _get_np():
    if np is None:
        return None
    if sys.modules.get("numpy", _initial_np) is None:
        return None
    return np


def _configure_udp_socket(sock: socket.socket) -> None:
    for opt in (socket.SO_RCVBUF, socket.SO_SNDBUF):
        try:
            sock.setsockopt(socket.SOL_SOCKET, opt, UDP_SOCKET_BUF_BYTES)
        except Exception:
            pass


def _is_blank_frame(frame: Any) -> bool:
    """Return True if frame is None, empty, or an all-zero / near-zero locked buffer (max <= 1)."""
    if frame is None:
        return True
    nplib = _get_np()
    if nplib is not None and isinstance(frame, nplib.ndarray):
        if frame.size == 0:
            return True
        return int(frame.max()) <= 1
    if hasattr(frame, "size"):
        try:
            if int(frame.size) == 0:
                return True
        except Exception:
            pass
    if hasattr(frame, "max"):
        try:
            return int(frame.max()) <= 1
        except Exception:
            pass
    if isinstance(frame, (bytes, bytearray, memoryview)):
        raw = bytes(frame)
        return len(raw) == 0 or max(raw) <= 1
    if hasattr(frame, "tobytes"):
        try:
            raw = frame.tobytes()
            return len(raw) == 0 or max(raw) <= 1
        except Exception:
            return True
    return False


def _frame_to_bgr640x360_bytes(frame: Any) -> Optional[bytes]:
    """Convert a non-blank frame into contiguous 640x360x3 uint8 BGR bytes (691,200 bytes)."""
    if _is_blank_frame(frame):
        return None
    nplib = _get_np()
    if nplib is not None and isinstance(frame, nplib.ndarray):
        arr = frame
        if arr.ndim == 2:
            arr = nplib.stack([arr, arr, arr], axis=-1)
        elif arr.ndim == 3 and arr.shape[2] == 4:
            arr = arr[:, :, :3]
        elif arr.ndim != 3 or arr.shape[2] != 3:
            return None

        if (arr.shape[0], arr.shape[1]) != (SHARED_FRAME_H, SHARED_FRAME_W):
            if cv2 is not None and hasattr(cv2, "resize"):
                arr = cv2.resize(arr, (SHARED_FRAME_W, SHARED_FRAME_H))
            else:
                ys = nplib.linspace(0, arr.shape[0] - 1, SHARED_FRAME_H).astype(int)
                xs = nplib.linspace(0, arr.shape[1] - 1, SHARED_FRAME_W).astype(int)
                arr = arr[nplib.ix_(ys, xs)]

        raw = nplib.ascontiguousarray(arr, dtype=nplib.uint8).tobytes()
        return raw if len(raw) == SHARED_FRAME_BYTES else None

    if isinstance(frame, (bytes, bytearray, memoryview)):
        raw = bytes(frame)
        return raw if len(raw) == SHARED_FRAME_BYTES else None

    return None


class _SharedFrameBroadcaster:
    """Lock-free seqlock publisher writing 640x360 BGR frames into multiprocessing.shared_memory."""

    def __init__(self, name: str = SHARED_CAM_DEFAULT_NAME) -> None:
        self.name = str(name)
        self._shm: Optional[Any] = None
        self._created = False
        self._lock = threading.Lock()

    def _ensure_open(self) -> Optional[Any]:
        if shared_memory is None:
            return None
        if self._shm is not None:
            return self._shm
        try:
            shm = shared_memory.SharedMemory(
                name=self.name, create=True, size=SHARED_TOTAL_BYTES
            )
            self._created = True
        except FileExistsError:
            shm = shared_memory.SharedMemory(name=self.name, create=False)
            self._created = False
            if shm.size < SHARED_TOTAL_BYTES:
                try:
                    shm.close()
                except Exception:
                    pass
                return None
        except Exception:
            return None
        self._shm = shm
        return shm

    def publish(self, frame: Any, now_ms: Optional[int] = None) -> bool:
        bgr_bytes = _frame_to_bgr640x360_bytes(frame)
        if bgr_bytes is None:
            return False

        with self._lock:
            shm = self._ensure_open()
            if shm is None or getattr(shm, "buf", None) is None:
                return False
            try:
                buf = shm.buf
                (cur_seq,) = struct.unpack_from("!Q", buf, 0)
                base_even = cur_seq if (cur_seq % 2 == 0) else (cur_seq + 1)
                odd_seq = (base_even + 1) & 0xFFFFFFFFFFFFFFFF
                even_seq = (base_even + 2) & 0xFFFFFFFFFFFFFFFF
                if even_seq == 0:
                    odd_seq, even_seq = 1, 2
                ts_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)

                # 1. Odd seq_start marks write in-progress
                struct.pack_into(
                    SHARED_HDR_FMT, buf, 0, odd_seq, ts_ms, SHARED_FRAME_W, SHARED_FRAME_H
                )
                # 2. Copy 691,200 BGR bytes (release sub-memoryview immediately so close() never fails)
                body_mv = buf[SHARED_HDR_SIZE : SHARED_HDR_SIZE + SHARED_FRAME_BYTES]
                try:
                    body_mv[:] = bgr_bytes
                finally:
                    body_mv.release()
                # 3. Write even seq_end trailer
                struct.pack_into(SHARED_TRL_FMT, buf, SHARED_TRL_OFFSET, even_seq)
                # 4. Commit even seq_start header
                struct.pack_into(
                    SHARED_HDR_FMT, buf, 0, even_seq, ts_ms, SHARED_FRAME_W, SHARED_FRAME_H
                )
                return True
            except Exception:
                return False

    def close(self) -> None:
        with self._lock:
            shm = self._shm
            self._shm = None
            created = self._created
            self._created = False
            if shm is not None:
                # Write seqlocked tombstone (timestamp_ms = 0) so readers immediately detect publisher stop
                try:
                    buf = shm.buf
                    if buf is not None:
                        (cur_seq,) = struct.unpack_from("!Q", buf, 0)
                        base_even = cur_seq if (cur_seq % 2 == 0) else (cur_seq + 1)
                        odd_seq = (base_even + 1) & 0xFFFFFFFFFFFFFFFF
                        even_seq = (base_even + 2) & 0xFFFFFFFFFFFFFFFF
                        if even_seq == 0:
                            odd_seq, even_seq = 1, 2
                        struct.pack_into(
                            SHARED_HDR_FMT, buf, 0, odd_seq, 0, SHARED_FRAME_W, SHARED_FRAME_H
                        )
                        struct.pack_into(SHARED_TRL_FMT, buf, SHARED_TRL_OFFSET, even_seq)
                        struct.pack_into(
                            SHARED_HDR_FMT, buf, 0, even_seq, 0, SHARED_FRAME_W, SHARED_FRAME_H
                        )
                except Exception:
                    pass
                try:
                    shm.close()
                except Exception:
                    pass
                if created and not sys.platform.startswith("win"):
                    try:
                        shm.unlink()
                    except Exception:
                        pass


class _SharedCameraCapture:
    """cv2.VideoCapture-compatible reader backed by multiprocessing.shared_memory seqlock."""

    is_shared: bool = True

    def __init__(
        self,
        name: str = SHARED_CAM_DEFAULT_NAME,
        max_age_ms: int = SHARED_STALE_MS,
    ) -> None:
        if shared_memory is None:
            raise RuntimeError("multiprocessing.shared_memory is unavailable")
        self.name = str(name)
        self.max_age_ms = int(max_age_ms)
        self._lock = threading.Lock()
        self.last_seq: int = 0
        self.last_timestamp_ms: int = 0

        shm = shared_memory.SharedMemory(name=self.name, create=False)
        if shm.size < SHARED_TOTAL_BYTES:
            try:
                shm.close()
            except Exception:
                pass
            raise RuntimeError("Shared camera buffer size mismatch")
        self._shm: Optional[Any] = shm

    @classmethod
    def open_if_fresh(
        cls,
        name: str = SHARED_CAM_DEFAULT_NAME,
        max_age_ms: int = SHARED_FRESH_MS,
    ) -> Optional["_SharedCameraCapture"]:
        try:
            cap = cls(name=name, max_age_ms=SHARED_STALE_MS)
        except Exception:
            return None
        ok, frame = cap.read(max_age_ms=max_age_ms)
        if ok and frame is not None and not _is_blank_frame(frame):
            return cap
        cap.release()
        return None

    def isOpened(self) -> bool:
        return self._shm is not None

    def read(
        self,
        max_age_ms: Optional[int] = None,
        now_ms: Optional[int] = None,
    ) -> Tuple[bool, Any]:
        limit_ms = self.max_age_ms if max_age_ms is None else int(max_age_ms)
        with self._lock:
            shm = self._shm
            if shm is None or getattr(shm, "buf", None) is None:
                return False, None
            buf = shm.buf
            cur_now_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)

            for attempt in range(3):
                try:
                    s1, ts_ms, width, height = struct.unpack_from(SHARED_HDR_FMT, buf, 0)
                    (t1,) = struct.unpack_from(SHARED_TRL_FMT, buf, SHARED_TRL_OFFSET)
                except Exception:
                    return False, None

                if s1 == 0 or (s1 % 2 != 0) or s1 != t1:
                    if attempt < 2:
                        time.sleep(0.001)
                    continue

                if ts_ms == 0 or width != SHARED_FRAME_W or height != SHARED_FRAME_H:
                    return False, None

                if abs(cur_now_ms - int(ts_ms)) > limit_ms:
                    return False, None

                body_mv = buf[SHARED_HDR_SIZE : SHARED_HDR_SIZE + SHARED_FRAME_BYTES]
                try:
                    raw_bytes = body_mv.tobytes()
                finally:
                    body_mv.release()

                try:
                    (s2,) = struct.unpack_from(SHARED_TRL_FMT, buf, SHARED_TRL_OFFSET)
                    (s1_post,) = struct.unpack_from("!Q", buf, 0)
                except Exception:
                    return False, None

                if s1 == s2 and s1 == s1_post and s1 > 0 and (s1 % 2 == 0):
                    self.last_seq = s1
                    self.last_timestamp_ms = int(ts_ms)
                    nplib = _get_np()
                    if nplib is not None:
                        arr = (
                            nplib.frombuffer(raw_bytes, dtype=nplib.uint8)
                            .reshape((SHARED_FRAME_H, SHARED_FRAME_W, SHARED_FRAME_CHANNELS))
                            .copy()
                        )
                        if _is_blank_frame(arr):
                            return False, None
                        return True, arr
                    if _is_blank_frame(raw_bytes):
                        return False, None
                    return True, raw_bytes

                if attempt < 2:
                    time.sleep(0.001)

            return False, None

    def release(self) -> None:
        with self._lock:
            shm = self._shm
            self._shm = None
            if shm is not None:
                try:
                    shm.close()
                except Exception:
                    pass


def _media_aad(mtype: int, room: str, user: str, seq: int) -> bytes:
    room_b = room.encode("utf-8")
    user_b = user.encode("utf-8")
    header = struct.pack(
        HDR_FMT, MAGIC, mtype, len(room_b), len(user_b), seq & 0xFFFFFFFF
    )
    return header + room_b + user_b


def _pack(mtype: int, room: str, user: str, seq: int, payload: bytes) -> bytes:
    return _media_aad(mtype, room, user, seq) + payload


def _parse(data: bytes):
    if len(data) < HDR_SIZE:
        return None
    magic, mtype, rlen, ulen, seq = struct.unpack(HDR_FMT, data[:HDR_SIZE])
    if magic != MAGIC or rlen == 0 or ulen == 0:
        return None
    if HDR_SIZE + rlen + ulen > len(data):
        return None
    off = HDR_SIZE
    try:
        room = data[off:off + rlen].decode("utf-8")
        off += rlen
        user = data[off:off + ulen].decode("utf-8")
        off += ulen
    except Exception:
        return None
    payload = data[off:]
    return mtype, room, user, seq, payload


def fragment_frame(
    room: str,
    user: str,
    frame_id: int,
    jpeg_bytes: bytes,
    start_seq: int = 1,
    mtu: int = MTU_LIMIT,
    media_key: Optional[bytes] = None,
) -> List[bytes]:
    """Split a JPEG frame into HPH1 UDP datagrams each <= `mtu` bytes.

    Each MSG_VIDEO payload starts with FRAG_FMT (`!IHH`: frame_id, frag_idx, frag_total)
    followed by the fragment slice of `jpeg_bytes`. When `media_key` is provided,
    each fragment payload is encrypted with AES-256-GCM bound to the HPH1 header AAD.
    """
    if not jpeg_bytes:
        return []
    room_b = room.encode("utf-8")
    user_b = user.encode("utf-8")
    if not room_b or not user_b:
        raise ValueError("room and user must be non-empty")

    overhead = HDR_SIZE + len(room_b) + len(user_b) + FRAG_HDR_SIZE
    if media_key is not None:
        overhead += AES_GCM_OVERHEAD
    max_chunk = int(mtu) - overhead
    if max_chunk <= 0:
        raise ValueError(f"MTU ({mtu}) too small for headers ({overhead} bytes)")

    frag_total = (len(jpeg_bytes) + max_chunk - 1) // max_chunk
    if frag_total > 0xFFFF:
        raise ValueError(f"Frame requires {frag_total} fragments (max 65535)")

    fid = frame_id & 0xFFFFFFFF
    packets: List[bytes] = []
    for frag_idx in range(frag_total):
        start = frag_idx * max_chunk
        chunk = jpeg_bytes[start:start + max_chunk]
        frag_hdr = struct.pack(FRAG_FMT, fid, frag_idx, frag_total)
        seq = (start_seq + frag_idx) & 0xFFFFFFFF
        payload = frag_hdr + chunk
        if media_key is not None:
            payload = aes_encrypt(
                payload,
                media_key,
                aad=_media_aad(MSG_VIDEO, room, user, seq),
            )
        pkt = _pack(MSG_VIDEO, room, user, seq, payload)
        packets.append(pkt)
    return packets


def _is_stale_frame_id(frame_id: int, last_completed: int) -> bool:
    """RFC 1982 serial number comparison for uint32 frame_ids."""
    diff = (frame_id - last_completed) & 0xFFFFFFFF
    return diff == 0 or diff >= 0x80000000


@dataclass
class _PartialFrame:
    frag_total: int
    created_at: float
    chunks: Dict[int, bytes] = field(default_factory=dict)


@dataclass
class _UserReassemblyState:
    last_completed: Optional[int] = None
    last_completed_at: float = 0.0
    pending: Dict[int, _PartialFrame] = field(default_factory=dict)


class FrameReassembler:
    """Reassembles MTU-fragmented video frames per sender user.

    - Rejects malformed fragment headers (frag_total == 0, frag_idx >= frag_total, empty chunk).
    - Tracks `last_completed_frame_id` per user and strictly discards stale/out-of-order
      frames (`frame_id <= last_completed`) during an active stream, while resetting cleanly
      if a sender restarts after `reset_after` seconds of inactivity.
    - Evicts incomplete frames older than `timeout` (`REASSEMBLY_TIMEOUT`) and evicts
      any older incomplete frames as soon as a newer frame completes for that user.
    """

    def __init__(
        self,
        timeout: float = REASSEMBLY_TIMEOUT,
        reset_after: float = 2.0,
        max_pending_per_user: int = 8,
    ) -> None:
        self.timeout = float(timeout)
        self.reset_after = float(reset_after)
        self.max_pending_per_user = max(1, int(max_pending_per_user))
        self._users: Dict[str, _UserReassemblyState] = {}
        self._lock = threading.Lock()

        # Diagnostic counters
        self.completed_frames = 0
        self.dropped_stale = 0
        self.dropped_incomplete = 0
        self.dropped_invalid = 0

    def _evict_user_expired(self, state: _UserReassemblyState, now: float) -> int:
        expired = [
            fid
            for fid, buf in state.pending.items()
            if (now - buf.created_at) > self.timeout
        ]
        for fid in expired:
            state.pending.pop(fid, None)
        self.dropped_incomplete += len(expired)
        return len(expired)

    def evict_expired(self, now: Optional[float] = None) -> int:
        ts = time.monotonic() if now is None else float(now)
        evicted = 0
        with self._lock:
            for state in self._users.values():
                evicted += self._evict_user_expired(state, ts)
        return evicted

    def add_fragment(
        self,
        user: str,
        payload: bytes,
        now: Optional[float] = None,
    ) -> Optional[bytes]:
        if len(payload) <= FRAG_HDR_SIZE:
            with self._lock:
                self.dropped_invalid += 1
            return None

        frame_id, frag_idx, frag_total = struct.unpack(FRAG_FMT, payload[:FRAG_HDR_SIZE])
        chunk = payload[FRAG_HDR_SIZE:]
        if frag_total == 0 or frag_idx >= frag_total or not chunk:
            with self._lock:
                self.dropped_invalid += 1
            return None

        ts = time.monotonic() if now is None else float(now)

        with self._lock:
            state = self._users.get(user)
            if state is None:
                state = _UserReassemblyState()
                self._users[user] = state

            self._evict_user_expired(state, ts)

            if state.last_completed is not None:
                if (ts - state.last_completed_at) >= self.reset_after:
                    # Sender restarted after prolonged inactivity
                    self.dropped_incomplete += len(state.pending)
                    state.pending.clear()
                    state.last_completed = None
                elif _is_stale_frame_id(frame_id, state.last_completed):
                    self.dropped_stale += 1
                    return None

            buf = state.pending.get(frame_id)
            if buf is None:
                while len(state.pending) >= self.max_pending_per_user:
                    oldest_fid = min(
                        state.pending, key=lambda fid: state.pending[fid].created_at
                    )
                    state.pending.pop(oldest_fid, None)
                    self.dropped_incomplete += 1
                buf = _PartialFrame(frag_total=frag_total, created_at=ts)
                state.pending[frame_id] = buf
            elif buf.frag_total != frag_total:
                # Conflicting fragment count for the same frame_id -> discard corrupt buffer
                state.pending.pop(frame_id, None)
                self.dropped_invalid += 1
                return None

            buf.chunks[frag_idx] = chunk

            if len(buf.chunks) < buf.frag_total:
                return None

            # Complete frame: assemble fragments 0..frag_total-1 in strict order
            frame_bytes = b"".join(buf.chunks[i] for i in range(buf.frag_total))
            state.pending.pop(frame_id, None)
            state.last_completed = frame_id
            state.last_completed_at = ts

            # Evict any older incomplete frames for this user
            older_fids = [
                fid
                for fid in state.pending
                if _is_stale_frame_id(fid, frame_id)
            ]
            for fid in older_fids:
                state.pending.pop(fid, None)
            self.dropped_incomplete += len(older_fids)

            self.completed_frames += 1
            return frame_bytes

    def feed_packet(
        self,
        data: bytes,
        expected_room: Optional[str] = None,
        self_user: Optional[str] = None,
        now: Optional[float] = None,
        media_key: Optional[bytes] = None,
    ) -> Optional[Tuple[str, bytes]]:
        parsed = _parse(data)
        if not parsed:
            return None
        mtype, room, user, seq, payload = parsed
        if mtype != MSG_VIDEO:
            return None
        if expected_room is not None and room != expected_room:
            return None
        if self_user is not None and user == self_user:
            return None
        if media_key is not None:
            try:
                payload = aes_decrypt(
                    payload,
                    media_key,
                    aad=_media_aad(mtype, room, user, seq),
                )
            except Exception:
                with self._lock:
                    self.dropped_invalid += 1
                return None
        frame = self.add_fragment(user, payload, now=now)
        if frame is None:
            return None
        return user, frame

    def remove_user(self, user: str) -> None:
        with self._lock:
            self._users.pop(user, None)

    def clear(self) -> None:
        with self._lock:
            self._users.clear()


class VideoCallClient:
    """UDP video client supporting MTU 1200B fragmentation, receive-only startup, and SharedMemory webcam relay."""

    def __init__(
        self,
        host: str,
        port: int,
        on_remote_frame: Optional[Callable[[str, bytes], None]] = None,
        on_local_frame: Optional[Callable[[Any], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        target_fps: float = 15.0,
        shared_cam_name: Optional[str] = None,
        token: str = "",
        media_key: Optional[bytes] = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        _configure_udp_socket(self.sock)
        self.sock.settimeout(0.5)

        self.room = "default"
        self.user = "user"
        self.token: str = token or ""
        self.media_key: Optional[bytes] = media_key
        self._alive = False
        self._seq = 0
        self._frame_id = 0

        self._tx: Optional[threading.Thread] = None
        self._rx: Optional[threading.Thread] = None
        self._cap: Optional[Any] = None
        self._cap_lock = threading.Lock()
        self._warmup_frame: Optional[Any] = None
        self.shared_cam_name: Optional[str] = shared_cam_name
        self._broadcaster: Optional[_SharedFrameBroadcaster] = None
        self.is_shared_camera: bool = False

        self._on_remote_frame = on_remote_frame
        self._on_local_frame = on_local_frame
        self.on_error = on_error
        self.target_fps = max(1.0, float(target_fps))
        self.cam_visible = False
        self._reassembler = FrameReassembler(timeout=REASSEMBLY_TIMEOUT)

    def _resolve_shared_cam_name(self) -> str:
        if self.shared_cam_name:
            return str(self.shared_cam_name)
        if SHARED_CAM_NAME != "hph_meeting_shared_cam_v1":
            return str(SHARED_CAM_NAME)
        return str(SHARED_CAM_DEFAULT_NAME)

    def _close_broadcaster_unlocked(self) -> None:
        bc = self._broadcaster
        self._broadcaster = None
        if bc is not None:
            try:
                bc.close()
            except Exception:
                pass

    def _publish_shared_frame_unlocked(self, frame: Any) -> None:
        if frame is None or _is_blank_frame(frame):
            return
        shm_name = self._resolve_shared_cam_name()
        if self._broadcaster is None or self._broadcaster.name != shm_name:
            self._close_broadcaster_unlocked()
            self._broadcaster = _SharedFrameBroadcaster(name=shm_name)
        self._broadcaster.publish(frame)

    def _report_error(self, message: str) -> None:
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:
                pass

    def _open_physical_camera(self):
        if cv2 is None:
            raise RuntimeError("OpenCV (opencv-python) is not installed")

        backends: List[Optional[int]] = []
        if sys.platform.startswith("win") and hasattr(cv2, "CAP_DSHOW"):
            backends.append(int(cv2.CAP_DSHOW))
        backends.append(None)

        prop_w = getattr(cv2, "CAP_PROP_FRAME_WIDTH", 3)
        prop_h = getattr(cv2, "CAP_PROP_FRAME_HEIGHT", 4)

        for idx in (0, 1, 2):
            for backend in backends:
                cap = None
                try:
                    if backend is not None:
                        cap = cv2.VideoCapture(idx, backend)
                    else:
                        cap = cv2.VideoCapture(idx)
                except Exception:
                    cap = None

                if cap is None:
                    continue

                opened = False
                try:
                    opened = bool(cap.isOpened())
                except Exception:
                    opened = False

                if not opened:
                    try:
                        cap.release()
                    except Exception:
                        pass
                    continue

                if hasattr(cap, "set"):
                    try:
                        cap.set(prop_w, SHARED_FRAME_W)
                        cap.set(prop_h, SHARED_FRAME_H)
                    except Exception:
                        pass

                max_wait = 0.35 if idx == 0 else 0.10
                deadline = time.monotonic() + max_wait
                valid_frame = None
                for attempt in range(WARMUP_MAX_FRAMES):
                    t_read = time.monotonic()
                    try:
                        ok, frame = cap.read()
                    except Exception:
                        ok, frame = False, None

                    if ok and frame is not None and not _is_blank_frame(frame):
                        valid_frame = frame
                        break

                    now_m = time.monotonic()
                    if now_m >= deadline:
                        break
                    if (now_m - t_read) < 0.005 and (attempt + 1) < WARMUP_MAX_FRAMES:
                        step_sleep = 0.015 if idx == 0 else 0.005
                        time.sleep(min(step_sleep, max(0.0, deadline - now_m)))

                if valid_frame is not None:
                    self._warmup_frame = valid_frame
                    return cap

                try:
                    cap.release()
                except Exception:
                    pass

        raise RuntimeError("Cannot open camera (no webcam found or camera is locked)")

    def _open_camera(self):
        self._warmup_frame = None
        try:
            return self._open_physical_camera()
        except Exception as phys_err:
            shared_cap = _SharedCameraCapture.open_if_fresh(
                name=self._resolve_shared_cam_name(),
                max_age_ms=SHARED_FRESH_MS,
            )
            if shared_cap is not None:
                return shared_cap
            raise phys_err

    def _token_bytes(self) -> bytes:
        return (getattr(self, "token", "") or "").encode("utf-8")

    def start(
        self,
        room: str,
        user: str,
        cam_enabled: bool = False,
        token: Optional[str] = None,
        media_key: Optional[bytes] = None,
    ) -> None:
        self.room = room
        self.user = user
        if token is not None:
            self.token = token
        if media_key is not None:
            self.media_key = media_key
        self._alive = True
        self.cam_visible = False
        self._reassembler.clear()

        if cam_enabled:
            self.set_cam_enabled(True)

        join_pkt = _pack(MSG_JOIN, self.room, self.user, 0, self._token_bytes())
        for _ in range(2):
            try:
                self.sock.sendto(join_pkt, (self.host, self.port))
            except Exception as e:
                self._report_error(f"JOIN error: {e}")
                break

        self._tx = threading.Thread(target=self._tx_loop, daemon=True)
        self._rx = threading.Thread(target=self._rx_loop, daemon=True)
        self._tx.start()
        self._rx.start()

    def set_cam_enabled(self, enabled: bool) -> bool:
        """Thread-safely open or release webcam; never raises if camera is unavailable."""
        want = bool(enabled)
        with self._cap_lock:
            if not want:
                self.cam_visible = False
                self.is_shared_camera = False
                self._warmup_frame = None
                cap = self._cap
                self._cap = None
                # Release physical capture BEFORE closing broadcaster so promoted readers find unlocked cam
                if cap is not None:
                    try:
                        cap.release()
                    except Exception:
                        pass
                self._close_broadcaster_unlocked()
                return False

            if self._cap is None:
                self._warmup_frame = None
                try:
                    self._cap = self._open_camera()
                except Exception as e:
                    self._cap = None
                    self._warmup_frame = None
                    self.cam_visible = False
                    self.is_shared_camera = False
                    self._close_broadcaster_unlocked()
                    self._report_error(f"Camera error: {e}")
                    return False

            self.is_shared_camera = bool(getattr(self._cap, "is_shared", False))
            if self.is_shared_camera:
                self._close_broadcaster_unlocked()
            elif self._warmup_frame is not None:
                self._publish_shared_frame_unlocked(self._warmup_frame)
                self._warmup_frame = None

            self.cam_visible = True
            return True

    def stop(self) -> None:
        self._alive = False
        self.cam_visible = False
        try:
            self.sock.sendto(
                _pack(MSG_LEAVE, self.room, self.user, 0, self._token_bytes()),
                (self.host, self.port),
            )
        except Exception:
            pass
        try:
            self.sock.close()
        except Exception:
            pass

        current = threading.current_thread()
        for t in (self._tx, self._rx):
            if t is not None and t is not current and t.is_alive():
                t.join(timeout=1.0)
        self._tx = None
        self._rx = None

        with self._cap_lock:
            self.is_shared_camera = False
            self._warmup_frame = None
            cap = self._cap
            self._cap = None
            if cap is not None:
                try:
                    cap.release()
                except Exception:
                    pass
            self._close_broadcaster_unlocked()
        self._reassembler.clear()

    def _encode_jpeg(self, frame: Any) -> Optional[bytes]:
        if cv2 is None:
            return None
        if (
            hasattr(frame, "shape")
            and len(frame.shape) >= 2
            and (int(frame.shape[0]), int(frame.shape[1])) == (SHARED_FRAME_H, SHARED_FRAME_W)
        ):
            resized = frame
        elif hasattr(cv2, "resize"):
            resized = cv2.resize(frame, (SHARED_FRAME_W, SHARED_FRAME_H))
        else:
            resized = frame
        for quality, limit in ((65, 45_000), (50, 70_000), (35, MAX_FRAME_BYTES)):
            ok, buf = cv2.imencode(
                ".jpg", resized, [int(cv2.IMWRITE_JPEG_QUALITY), quality]
            )
            if not ok:
                return None
            data = buf.tobytes()
            if len(data) <= limit:
                return data
        return None

    def _tx_loop(self) -> None:
        frame_interval = 1.0 / self.target_fps
        next_keep = time.monotonic() + min(INITIAL_KEEPALIVE_DELAY, KEEPALIVE_INTERVAL)
        shared_stale_since: Optional[float] = None
        last_promote_attempt: float = 0.0

        while self._alive:
            loop_start = time.monotonic()
            try:
                if loop_start >= next_keep:
                    self.sock.sendto(
                        _pack(MSG_KEEPALIVE, self.room, self.user, 0, self._token_bytes()),
                        (self.host, self.port),
                    )
                    next_keep = loop_start + KEEPALIVE_INTERVAL

                if not self.cam_visible:
                    shared_stale_since = None
                    time.sleep(0.05)
                    continue

                disable_error: Optional[str] = None
                with self._cap_lock:
                    if not self.cam_visible or self._cap is None:
                        ok, frame = False, None
                    else:
                        is_shared = bool(getattr(self._cap, "is_shared", False))
                        self.is_shared_camera = is_shared
                        ok, frame = self._cap.read()

                        if ok and frame is not None and not _is_blank_frame(frame):
                            shared_stale_since = None
                            if not is_shared:
                                self._publish_shared_frame_unlocked(frame)
                        else:
                            ok, frame = False, None
                            if is_shared:
                                now_mono = time.monotonic()
                                if shared_stale_since is None:
                                    shared_stale_since = now_mono

                                # Attempt seamless auto-promotion to physical webcam
                                if (now_mono - last_promote_attempt) >= 0.35:
                                    last_promote_attempt = now_mono
                                    self._warmup_frame = None
                                    try:
                                        phys_cap = self._open_physical_camera()
                                    except Exception:
                                        phys_cap = None

                                    if phys_cap is not None and self._alive and self.cam_visible:
                                        old_cap = self._cap
                                        self._cap = phys_cap
                                        self.is_shared_camera = False
                                        if old_cap is not None:
                                            try:
                                                old_cap.release()
                                            except Exception:
                                                pass
                                        promoted_frame = self._warmup_frame
                                        self._warmup_frame = None
                                        if promoted_frame is None:
                                            r_ok, r_frame = phys_cap.read()
                                            if r_ok and r_frame is not None and not _is_blank_frame(r_frame):
                                                promoted_frame = r_frame
                                        if promoted_frame is not None:
                                            self._publish_shared_frame_unlocked(promoted_frame)
                                            ok, frame = True, promoted_frame
                                        shared_stale_since = None
                                    elif phys_cap is not None:
                                        try:
                                            phys_cap.release()
                                        except Exception:
                                            pass

                                if (
                                    not ok
                                    and shared_stale_since is not None
                                    and (time.monotonic() - shared_stale_since) > SHARED_DEAD_TIMEOUT
                                ):
                                    old_cap = self._cap
                                    self._cap = None
                                    self.cam_visible = False
                                    self.is_shared_camera = False
                                    if old_cap is not None:
                                        try:
                                            old_cap.release()
                                        except Exception:
                                            pass
                                    self._close_broadcaster_unlocked()
                                    shared_stale_since = None
                                    disable_error = (
                                        "Camera chia sẻ đã dừng và không mở được webcam vật lý."
                                    )

                if disable_error is not None:
                    self._report_error(disable_error)
                    time.sleep(0.05)
                    continue

                if not ok or frame is None:
                    time.sleep(0.05)
                    continue

                if self._on_local_frame is not None:
                    try:
                        self._on_local_frame(frame)
                    except Exception as e:
                        self._report_error(f"Local frame callback error: {e}")

                jpeg_bytes = self._encode_jpeg(frame)
                if not jpeg_bytes:
                    time.sleep(0.02)
                    continue

                self._frame_id = (self._frame_id + 1) & 0xFFFFFFFF
                start_seq = (self._seq + 1) & 0xFFFFFFFF
                packets = fragment_frame(
                    self.room,
                    self.user,
                    self._frame_id,
                    jpeg_bytes,
                    start_seq=start_seq,
                    mtu=MTU_LIMIT,
                    media_key=getattr(self, "media_key", None),
                )
                for pkt in packets:
                    if not self._alive:
                        break
                    self.sock.sendto(pkt, (self.host, self.port))
                self._seq = (self._seq + len(packets)) & 0xFFFFFFFF

                elapsed = time.monotonic() - loop_start
                remaining = frame_interval - elapsed
                if remaining > 0:
                    time.sleep(remaining)

            except Exception as e:
                if not self._alive:
                    break
                self._report_error(f"Video TX error: {e}")
                time.sleep(0.05)

    def _rx_loop(self) -> None:
        try:
            self.sock.settimeout(0.5)
        except Exception:
            pass
        while self._alive:
            try:
                data, _ = self.sock.recvfrom(65535)
            except socket.timeout:
                self._reassembler.evict_expired()
                continue
            except ConnectionResetError:
                if not self._alive:
                    break
                continue
            except OSError as e:
                if not self._alive:
                    break
                self._report_error(f"Video RX socket error: {e}")
                break
            except Exception as e:
                if not self._alive:
                    break
                self._report_error(f"Video RX error: {e}")
                continue

            if not self._alive:
                break

            result = self._reassembler.feed_packet(
                data,
                expected_room=self.room,
                self_user=self.user,
                media_key=getattr(self, "media_key", None),
            )
            if result is not None and self._on_remote_frame is not None:
                user, jpeg_bytes = result
                try:
                    self._on_remote_frame(user, jpeg_bytes)
                except Exception as e:
                    self._report_error(f"Remote frame callback error: {e}")
