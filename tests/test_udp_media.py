"""Integration & unit tests for UDPServer relay, rate limiting, MTU 1200B video fragmentation, and VoiceChatClient."""
from __future__ import annotations

import os
import socket
import struct
import threading
import time
from typing import List, Tuple

import server.auth as server_auth
from media import voice_chat
from media.video_call import (
    FRAG_FMT,
    MTU_LIMIT,
    FrameReassembler,
    VideoCallClient,
    fragment_frame,
)
from media.voice_chat import (
    HDR_FMT,
    MAGIC,
    MSG_JOIN,
    MSG_KEEPALIVE,
    MSG_LEAVE,
    MSG_VIDEO,
    MSG_VOICE,
    VoiceChatClient,
)
from media.voice_chat import _pack as pack_hph1
from media.voice_chat import _parse as parse_hph1
from server.udp_server import RateLimitConfig, UDPServer


def _make_udp_socket(timeout: float = 0.5) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(timeout)
    return s


def _recv_all_available(sock: socket.socket, wait: float = 0.15) -> List[bytes]:
    sock.settimeout(wait)
    out: List[bytes] = []
    while True:
        try:
            data, _ = sock.recvfrom(65535)
            out.append(data)
            sock.settimeout(0.03)
        except socket.timeout:
            break
    return out


# ============================================================================
# UDP Server Relay, Isolation, Malformed Packets & Rate Limiting
# ============================================================================

def test_udp_relay_room_isolation_switch_unjoined_and_malformed():
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0)
    srv.voice.start()
    srv.video.start()
    s_alice = _make_udp_socket()
    s_bob = _make_udp_socket()
    s_carol = _make_udp_socket()
    s_unjoined = _make_udp_socket()
    try:
        v_addr = ("127.0.0.1", srv.voice.port)
        vid_addr = ("127.0.0.1", srv.video.port)

        # 1) Malformed & truncated HPH1 packets must be ignored safely without crashing
        malformed_packets = [
            b"",
            b"HPH",  # shorter than HDR_SIZE
            b"XXXX" + b"\x00" * 20,  # bad magic
            struct.pack(HDR_FMT, MAGIC, MSG_JOIN, 0, 4, 1) + b"user",  # room_len == 0
            struct.pack(HDR_FMT, MAGIC, MSG_JOIN, 4, 0, 1) + b"room",  # user_len == 0
            struct.pack(HDR_FMT, MAGIC, MSG_JOIN, 50, 50, 1) + b"short",  # room_len+user_len > len(data)
            struct.pack(HDR_FMT, MAGIC, MSG_JOIN, 2, 2, 1) + b"\xff\xfe\xff\xfe",  # invalid UTF-8
        ]
        for bad in malformed_packets:
            s_unjoined.sendto(bad, v_addr)
            s_unjoined.sendto(bad, vid_addr)
        time.sleep(0.05)
        assert srv.voice.rooms == {}
        assert srv.video.rooms == {}

        # 2) Unjoined sender sending MSG_VOICE / MSG_VIDEO / unknown mtype is NOT relayed & creates NO room
        s_unjoined.sendto(pack_hph1(MSG_VOICE, "ghost_room", "stranger", 1, b"abc"), v_addr)
        s_unjoined.sendto(pack_hph1(MSG_VIDEO, "ghost_room", "stranger", 1, b"xyz"), vid_addr)
        s_unjoined.sendto(pack_hph1(99, "ghost_room", "stranger", 1, b"unk"), v_addr)
        time.sleep(0.05)
        assert srv.voice.rooms == {}
        assert srv.video.rooms == {}

        # 3) Join rooms: Alice & Bob in room1, Carol in room2 (authenticated with session tokens)
        alice_tok = server_auth.create_session("alice")[0].encode("utf-8")
        bob_tok = server_auth.create_session("bob")[0].encode("utf-8")
        carol_tok = server_auth.create_session("carol")[0].encode("utf-8")

        s_alice.sendto(pack_hph1(MSG_JOIN, "room1", "alice", 0, alice_tok), v_addr)
        s_bob.sendto(pack_hph1(MSG_JOIN, "room1", "bob", 0, bob_tok), v_addr)
        s_carol.sendto(pack_hph1(MSG_JOIN, "room2", "carol", 0, carol_tok), v_addr)
        time.sleep(0.05)

        # Wrong media type (MSG_VIDEO sent to voice port) is NOT relayed
        s_alice.sendto(pack_hph1(MSG_VIDEO, "room1", "alice", 1, b"wrongtype"), v_addr)
        assert _recv_all_available(s_bob, wait=0.1) == []

        # Valid MSG_VOICE from Alice -> Bob receives it; Alice & Carol do NOT
        voice_pkt = pack_hph1(MSG_VOICE, "room1", "alice", 2, b"pcm_audio_chunk")
        s_alice.sendto(voice_pkt, v_addr)

        bob_pkts = _recv_all_available(s_bob, wait=0.3)
        assert bob_pkts == [voice_pkt]
        assert _recv_all_available(s_alice, wait=0.08) == []
        assert _recv_all_available(s_carol, wait=0.08) == []

        # 4) Alice switches room via MSG_JOIN("room2") -> removed from room1, joins room2
        s_alice.sendto(pack_hph1(MSG_JOIN, "room2", "alice", 3, alice_tok), v_addr)
        time.sleep(0.05)
        assert s_alice.getsockname() not in srv.voice.rooms["room1"].users
        assert s_alice.getsockname() in srv.voice.rooms["room2"].users

        # Alice sends in room2 -> Carol receives, Bob does NOT
        voice_pkt2 = pack_hph1(MSG_VOICE, "room2", "alice", 4, b"hello_carol")
        s_alice.sendto(voice_pkt2, v_addr)
        assert _recv_all_available(s_carol, wait=0.3) == [voice_pkt2]
        assert _recv_all_available(s_bob, wait=0.08) == []

        # Alice cannot send into old room1 anymore
        s_alice.sendto(pack_hph1(MSG_VOICE, "room1", "alice", 5, b"old_room"), v_addr)
        assert _recv_all_available(s_bob, wait=0.08) == []

        # 5) Bob leaves room1 -> empty room1 is cleaned up
        s_bob.sendto(pack_hph1(MSG_LEAVE, "room1", "bob", 6, bob_tok), v_addr)
        time.sleep(0.05)
        assert "room1" not in srv.voice.rooms
    finally:
        s_alice.close()
        s_bob.close()
        s_carol.close()
        s_unjoined.close()
        srv.stop()


def test_udp_rate_limiting_drops_flood_while_legit_peer_keeps_low_latency():
    # Tight per-address voice rate limit so a small burst reliably triggers drops
    tight_limit = RateLimitConfig(max_pps=15, burst_pkts=10, max_bps=25_000)
    srv = UDPServer(
        host="127.0.0.1",
        voice_port=0,
        video_port=0,
        voice_rate_limit=tight_limit,
    )
    srv.voice.start()
    srv.video.start()

    s_flooder = _make_udp_socket()
    s_legit = _make_udp_socket()
    s_receiver = _make_udp_socket()
    try:
        v_addr = ("127.0.0.1", srv.voice.port)
        flooder_tok = server_auth.create_session("flooder")[0].encode("utf-8")
        legit_tok = server_auth.create_session("legit")[0].encode("utf-8")
        receiver_tok = server_auth.create_session("receiver")[0].encode("utf-8")
        s_flooder.sendto(pack_hph1(MSG_JOIN, "arena", "flooder", 0, flooder_tok), v_addr)
        s_legit.sendto(pack_hph1(MSG_JOIN, "arena", "legit", 0, legit_tok), v_addr)
        s_receiver.sendto(pack_hph1(MSG_JOIN, "arena", "receiver", 0, receiver_tok), v_addr)
        time.sleep(0.05)

        # Flood 120 packets immediately from flooder (far exceeding burst=10)
        flood_payload = b"F" * 640
        for seq in range(1, 121):
            s_flooder.sendto(pack_hph1(MSG_VOICE, "arena", "flooder", seq, flood_payload), v_addr)

        # Simultaneously send 5 legitimate packets from legit peer and measure latency
        legit_sent_at = time.monotonic()
        for seq in range(1, 6):
            s_legit.sendto(pack_hph1(MSG_VOICE, "arena", "legit", seq, f"legit-{seq}".encode()), v_addr)

        received = _recv_all_available(s_receiver, wait=0.4)
        elapsed = time.monotonic() - legit_sent_at

        flood_received = []
        legit_received = []
        for raw in received:
            parsed = parse_hph1(raw)
            assert parsed is not None
            _, _, user, seq, payload = parsed
            if user == "flooder":
                flood_received.append(seq)
            elif user == "legit":
                legit_received.append((seq, payload))

        # Flooder excess MUST be dropped; legitimate peer MUST arrive intact and quickly
        assert srv.voice.rate_limiter.total_dropped >= 80
        assert len(flood_received) < 30
        assert len(legit_received) == 5
        assert [s for s, _ in legit_received] == [1, 2, 3, 4, 5]
        assert elapsed < 1.0  # non-blocking limiter never sleeps!
    finally:
        s_flooder.close()
        s_legit.close()
        s_receiver.close()
        srv.stop()


# ============================================================================
# Video MTU 1200B Fragmentation, Live UDP Reassembly & Corrupt/Stale Discard
# ============================================================================

def test_video_mtu_1200_fragmentation_and_live_udp_reassembly():
    # Simulated 15 KB JPEG payload
    fake_jpeg = b"\xff\xd8" + os.urandom(15 * 1024 - 4) + b"\xff\xd9"
    assert len(fake_jpeg) == 15 * 1024

    packets = fragment_frame("room_vid", "alice", frame_id=1, jpeg_bytes=fake_jpeg, start_seq=10, mtu=MTU_LIMIT)
    assert len(packets) >= 13
    for pkt in packets:
        assert len(pkt) <= MTU_LIMIT, f"Packet exceeded MTU 1200B: {len(pkt)} bytes"

    # Send through live UDPServer (video port) into a real VideoCallClient receiver (cam_enabled=False)
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0)
    srv.voice.start()
    srv.video.start()

    got_frames: List[Tuple[str, bytes]] = []
    frame_evt = threading.Event()

    def on_remote(user: str, data: bytes) -> None:
        got_frames.append((user, data))
        frame_evt.set()

    receiver = VideoCallClient("127.0.0.1", srv.video.port, on_remote_frame=on_remote)
    sender_sock = _make_udp_socket()
    try:
        alice_tok = server_auth.create_session("alice")[0].encode("utf-8")
        bob_tok, _ = server_auth.create_session("bob")

        receiver.start("room_vid", "bob", cam_enabled=False, token=bob_tok)
        assert receiver.cam_visible is False
        assert receiver._cap is None  # webcam MUST NOT be opened in receive-only mode

        vid_addr = ("127.0.0.1", srv.video.port)
        sender_sock.sendto(pack_hph1(MSG_JOIN, "room_vid", "alice", 0, alice_tok), vid_addr)
        time.sleep(0.08)

        for pkt in packets:
            sender_sock.sendto(pkt, vid_addr)

        assert frame_evt.wait(timeout=2.0), "Receiver did not reassemble fragmented frame"
        assert len(got_frames) == 1
        assert got_frames[0][0] == "alice"
        assert got_frames[0][1] == fake_jpeg  # exact byte-for-byte equality!
    finally:
        receiver.stop()
        sender_sock.close()
        srv.stop()


def test_frame_reassembler_drops_corrupt_incomplete_and_stale_frames():
    reasm = FrameReassembler(timeout=0.25)
    t0 = 100.0

    frame_prev = b"\xff\xd8" + b"P" * 4000 + b"\xff\xd9"  # frame_id = 9
    frame_n = b"\xff\xd8" + b"N" * 15000 + b"\xff\xd9"    # frame_id = 10 (will lose 1 fragment)
    frame_n1 = b"\xff\xd8" + b"M" * 15000 + b"\xff\xd9"   # frame_id = 11 (complete)

    pkts_prev = fragment_frame("r1", "alice", frame_id=9, jpeg_bytes=frame_prev, mtu=MTU_LIMIT)
    pkts_n = fragment_frame("r1", "alice", frame_id=10, jpeg_bytes=frame_n, mtu=MTU_LIMIT)
    pkts_n1 = fragment_frame("r1", "alice", frame_id=11, jpeg_bytes=frame_n1, mtu=MTU_LIMIT)

    assert len(pkts_n) > 3 and len(pkts_n1) > 3

    # Deliver frame N (id=10) with middle fragment DROPPED
    drop_idx = len(pkts_n) // 2
    for idx, pkt in enumerate(pkts_n):
        if idx == drop_idx:
            continue
        assert reasm.feed_packet(pkt, expected_room="r1", self_user="bob", now=t0) is None

    # Deliver complete frame N+1 (id=11) -> must complete and discard incomplete frame N
    completed = None
    for pkt in pkts_n1:
        res = reasm.feed_packet(pkt, expected_room="r1", self_user="bob", now=t0 + 0.05)
        if res is not None:
            completed = res
    assert completed == ("alice", frame_n1)
    assert reasm.completed_frames == 1
    assert reasm.dropped_incomplete >= 1

    # Deliver the late missing fragment of frame N -> MUST be rejected as stale!
    assert reasm.feed_packet(pkts_n[drop_idx], expected_room="r1", self_user="bob", now=t0 + 0.06) is None
    assert reasm.dropped_stale >= 1

    # Deliver stale packets from frame N-1 (id=9) after N+1 completed -> ALL discarded!
    stale_before = reasm.dropped_stale
    for pkt in pkts_prev:
        assert reasm.feed_packet(pkt, expected_room="r1", self_user="bob", now=t0 + 0.07) is None
    assert reasm.dropped_stale == stale_before + len(pkts_prev)

    # Malformed fragment headers rejected cleanly
    inv_before = reasm.dropped_invalid
    assert reasm.add_fragment("alice", b"short", now=t0 + 0.08) is None
    assert reasm.add_fragment("alice", struct.pack(FRAG_FMT, 12, 0, 0) + b"x", now=t0 + 0.08) is None
    assert reasm.add_fragment("alice", struct.pack(FRAG_FMT, 12, 2, 2) + b"x", now=t0 + 0.08) is None
    assert reasm.add_fragment("alice", struct.pack(FRAG_FMT, 12, 0, 2), now=t0 + 0.08) is None
    assert reasm.dropped_invalid == inv_before + 4

    # Incomplete frame timeout eviction
    pkts_n2 = fragment_frame("r1", "alice", frame_id=12, jpeg_bytes=frame_n, mtu=MTU_LIMIT)
    assert reasm.feed_packet(pkts_n2[0], expected_room="r1", self_user="bob", now=t0 + 0.10) is None
    evicted = reasm.evict_expired(now=t0 + 0.50)
    assert evicted == 1


def test_video_client_cam_toggle_failure_and_release_safe(monkeypatch):
    errors: List[str] = []
    client = VideoCallClient("127.0.0.1", 10000, on_error=errors.append)
    try:
        # Failure to open camera must report via on_error, return False, and never raise
        def boom():
            raise RuntimeError("No webcam attached")

        monkeypatch.setattr(client, "_open_camera", boom)
        assert client.set_cam_enabled(True) is False
        assert client.cam_visible is False
        assert any("No webcam attached" in e for e in errors)

        # Fake camera opens cleanly and releases when disabled
        released = {"called": False}

        class FakeCap:
            def release(self):
                released["called"] = True

        monkeypatch.setattr(client, "_open_camera", lambda: FakeCap())
        assert client.set_cam_enabled(True) is True
        assert client.cam_visible is True
        assert client.set_cam_enabled(False) is False
        assert client.cam_visible is False
        assert released["called"] is True
        assert client._cap is None
    finally:
        client.stop()


# ============================================================================
# VoiceChatClient Muted Throttling (Zero Flood) & Optional NumPy Safety
# ============================================================================

def test_voice_tx_loop_muted_does_not_flood_and_paces_keepalive(monkeypatch):
    sent_packets: List[Tuple[bytes, Tuple[str, int]]] = []

    class FakeSocket:
        def sendto(self, data: bytes, addr: Tuple[str, int]) -> int:
            sent_packets.append((data, addr))
            return len(data)

        def close(self) -> None:
            pass

    # Bypass pyaudio __init__ requirement by constructing cleanly via __new__
    vc = VoiceChatClient.__new__(VoiceChatClient)
    vc.host = "127.0.0.1"
    vc.port = 9999
    vc.sock = FakeSocket()  # type: ignore[assignment]
    vc.room = "quiet_room"
    vc.user = "alice"
    vc._alive = True
    vc._seq = 0
    vc.mic_enabled = False
    vc._mic = None
    vc._mic_lock = threading.Lock()
    vc.on_error = None

    # Use a short keepalive interval so we can assert BOTH: 0 voice packets AND paced keepalive only
    monkeypatch.setattr(voice_chat, "KEEPALIVE_INTERVAL", 0.08)

    t = threading.Thread(target=vc._tx_loop, daemon=True)
    t.start()
    time.sleep(0.22)
    vc._alive = False
    t.join(timeout=1.0)
    assert not t.is_alive()

    voice_pkts = []
    keepalive_pkts = []
    for raw, _addr in sent_packets:
        parsed = parse_hph1(raw)
        assert parsed is not None
        mtype, room, user, _seq, payload = parsed
        assert room == "quiet_room" and user == "alice"
        if mtype == MSG_VOICE:
            voice_pkts.append(payload)
        elif mtype == MSG_KEEPALIVE:
            keepalive_pkts.append(payload)

    assert len(voice_pkts) == 0, f"Muted VoiceChatClient MUST NOT send MSG_VOICE, sent {len(voice_pkts)}"
    assert 1 <= len(keepalive_pkts) <= 4, f"Expected paced keepalives only, got {len(keepalive_pkts)}"


def test_voice_rx_loop_works_without_numpy(monkeypatch):
    """Verify VoiceChatClient._rx_loop plays received PCM even when numpy is unavailable."""
    written_chunks: List[bytes] = []
    wrote_evt = threading.Event()

    class FakeSpeaker:
        def write(self, data: bytes) -> None:
            written_chunks.append(data)
            wrote_evt.set()

    pcm_payload = b"\x01\x02" * 320  # 640 bytes (20ms 16kHz int16)
    incoming_pkt = pack_hph1(MSG_VOICE, "voice_room", "bob", 1, pcm_payload)

    srv_sock = _make_udp_socket()
    rx_sock = _make_udp_socket(timeout=0.2)

    vc = VoiceChatClient.__new__(VoiceChatClient)
    vc.host = "127.0.0.1"
    vc.port = srv_sock.getsockname()[1]
    vc.sock = rx_sock
    vc.room = "voice_room"
    vc.user = "alice"
    vc._alive = True
    vc._spk = FakeSpeaker()
    vc._spk_lock = threading.Lock()
    vc.volume_playback = 0.5  # triggers lazy numpy import path
    vc.on_error = None

    # Block numpy import to prove graceful fallback
    monkeypatch.setitem(__import__("sys").modules, "numpy", None)

    t = threading.Thread(target=vc._rx_loop, daemon=True)
    t.start()
    try:
        srv_sock.sendto(incoming_pkt, rx_sock.getsockname())
        assert wrote_evt.wait(timeout=1.5), "Speaker did not receive PCM payload"
        expected_scaled = voice_chat.scale_playback_pcm(pcm_payload, 0.5)
        assert expected_scaled == b"\x00\x01" * 320
        assert written_chunks == [expected_scaled]
    finally:
        vc._alive = False
        rx_sock.close()
        srv_sock.close()
        t.join(timeout=1.0)


def test_udp_video_default_rate_limit_passes_fragmented_stream_and_blocks_flood():
    """Verify default video rate limit relays a multi-frame MTU-1200B stream cleanly and low limit drops floods."""
    # 1) Default video rate limit passes 5 consecutive 18 KB fragmented frames into live VideoCallClient with 0 drops
    srv_default = UDPServer(host="127.0.0.1", voice_port=0, video_port=0)
    srv_default.voice.start()
    srv_default.video.start()

    completed: List[bytes] = []
    all_done = threading.Event()

    def on_frame(_user: str, data: bytes) -> None:
        completed.append(data)
        if len(completed) >= 5:
            all_done.set()

    receiver = VideoCallClient("127.0.0.1", srv_default.video.port, on_remote_frame=on_frame)
    s_tx = _make_udp_socket()
    try:
        alice_tok = server_auth.create_session("alice")[0].encode("utf-8")
        bob_tok, _ = server_auth.create_session("bob")

        receiver.start("vid_ok", "bob", cam_enabled=False, token=bob_tok)
        vid_addr = ("127.0.0.1", srv_default.video.port)
        s_tx.sendto(pack_hph1(MSG_JOIN, "vid_ok", "alice", 0, alice_tok), vid_addr)
        time.sleep(0.08)

        expected_frames = []
        seq = 1
        for fid in range(1, 6):
            payload = b"\xff\xd8" + bytes([fid]) * 18_000 + b"\xff\xd9"
            expected_frames.append(payload)
            pkts = fragment_frame("vid_ok", "alice", fid, payload, start_seq=seq, mtu=MTU_LIMIT)
            seq += len(pkts)
            for p in pkts:
                s_tx.sendto(p, vid_addr)
            time.sleep(0.04)

        assert all_done.wait(timeout=2.0), f"Only received {len(completed)}/5 frames"
        assert srv_default.video.rate_limiter.total_dropped == 0
        assert completed == expected_frames
    finally:
        receiver.stop()
        s_tx.close()
        srv_default.stop()

    # 2) Video flood exceeding configured video_rate_limit is dropped while legitimate video peer succeeds
    tight_vid = RateLimitConfig(max_pps=25, burst_pkts=15, max_bps=30_000)
    srv_limited = UDPServer(
        host="127.0.0.1",
        voice_port=0,
        video_port=0,
        video_rate_limit=tight_vid,
    )
    srv_limited.voice.start()
    srv_limited.video.start()

    legit_frames: List[bytes] = []
    legit_evt = threading.Event()

    def on_legit_frame(user: str, data: bytes) -> None:
        if user == "legit_cam":
            legit_frames.append(data)
            legit_evt.set()

    rx_client = VideoCallClient("127.0.0.1", srv_limited.video.port, on_remote_frame=on_legit_frame)
    s_flood = _make_udp_socket()
    s_legit = _make_udp_socket()
    try:
        viewer_tok, _ = server_auth.create_session("viewer")
        flood_tok = server_auth.create_session("flood_cam")[0].encode("utf-8")
        legit_tok = server_auth.create_session("legit_cam")[0].encode("utf-8")

        rx_client.start("vid_rl", "viewer", cam_enabled=False, token=viewer_tok)
        vid_addr = ("127.0.0.1", srv_limited.video.port)
        s_flood.sendto(pack_hph1(MSG_JOIN, "vid_rl", "flood_cam", 0, flood_tok), vid_addr)
        s_legit.sendto(pack_hph1(MSG_JOIN, "vid_rl", "legit_cam", 0, legit_tok), vid_addr)
        time.sleep(0.08)

        # Flood 120 video packets from flood_cam
        flood_pkt = pack_hph1(MSG_VIDEO, "vid_rl", "flood_cam", 1, b"X" * 1100)
        for _ in range(120):
            s_flood.sendto(flood_pkt, vid_addr)

        # Legitimate small fragmented frame from legit_cam arrives intact
        legit_jpeg = b"\xff\xd8" + b"L" * 4000 + b"\xff\xd9"
        for pkt in fragment_frame("vid_rl", "legit_cam", 1, legit_jpeg, mtu=MTU_LIMIT):
            s_legit.sendto(pkt, vid_addr)

        assert legit_evt.wait(timeout=2.0), "Legitimate video frame blocked by flood"
        assert legit_frames == [legit_jpeg]
        assert srv_limited.video.rate_limiter.total_dropped >= 80
    finally:
        rx_client.stop()
        s_flood.close()
        s_legit.close()
        srv_limited.stop()

