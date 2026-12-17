"""TDD tests for end-to-end AES-256-GCM UDP voice & video media encryption with AAD."""
from __future__ import annotations

import asyncio
import base64
import os
import socket
import struct
import threading
import time
from typing import List, Optional, Tuple

import pytest
from cryptography.exceptions import InvalidTag

import client.gui_room as gui_room
import media.video_call as video_call
import media.voice_chat as voice_chat
import server.auth as server_auth
import server.rooms as room_mgr
import server.tcp_state as tcp_state
from client.app import MeetingApp
from media.video_call import (
    MTU_LIMIT,
    FrameReassembler,
    VideoCallClient,
    fragment_frame,
)
from media.voice_chat import (
    HDR_FMT,
    MAGIC,
    MSG_JOIN,
    MSG_VIDEO,
    MSG_VOICE,
    VoiceChatClient,
    _pack as pack_hph1,
    _parse as parse_hph1,
)
from server.udp_server import UDPServer
from server.utils import aes_decrypt, aes_encrypt, generate_session_key
from tests.conftest import AsyncTCPTestClient, start_test_tcp_server


def _make_udp_socket(timeout: float = 0.5) -> socket.socket:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.bind(("127.0.0.1", 0))
    s.settimeout(timeout)
    return s


# ============================================================================
# 1. AES-GCM AAD & Short Ciphertext Primitives
# ============================================================================

def test_aes_gcm_aad_matching_mismatched_and_short_ciphertext():
    from server.utils import AES_GCM_NONCE_LEN, AES_GCM_OVERHEAD, AES_GCM_TAG_LEN

    assert AES_GCM_NONCE_LEN == 12
    assert AES_GCM_TAG_LEN == 16
    assert AES_GCM_OVERHEAD == 28

    key = generate_session_key()
    plaintext = b"voice-and-video-media-frame"
    aad = b"HPH1\x01\x00\x04\x00\x05\x00\x00\x00\x01roomalice"

    # Backward-compatible default (aad=None)
    blob_no_aad = aes_encrypt(plaintext, key)
    assert len(blob_no_aad) == len(plaintext) + AES_GCM_OVERHEAD
    assert aes_decrypt(blob_no_aad, key) == plaintext

    # Matching AAD succeeds
    blob = aes_encrypt(plaintext, key, aad=aad)
    assert len(blob) == len(plaintext) + AES_GCM_OVERHEAD
    assert plaintext not in blob
    assert aes_decrypt(blob, key, aad=aad) == plaintext

    # Mismatched AAD or missing AAD fails with InvalidTag
    with pytest.raises(InvalidTag):
        aes_decrypt(blob, key, aad=aad[:-1] + b"X")
    with pytest.raises(InvalidTag):
        aes_decrypt(blob, key, aad=None)

    # Short ciphertext (< 28 bytes) raises ValueError("Ciphertext too short")
    for short in (b"", b"short", b"\x00" * (AES_GCM_OVERHEAD - 1)):
        with pytest.raises(ValueError, match="Ciphertext too short"):
            aes_decrypt(short, key, aad=aad)


# ============================================================================
# 2. Per-Room Media Key Lifecycle via TCP Server
# ============================================================================

def test_tcp_server_issues_room_media_key_and_rotates_after_room_empties():
    async def scenario():
        srv, port = await start_test_tcp_server()
        alice = await AsyncTCPTestClient.connect("127.0.0.1", port)
        bob = await AsyncTCPTestClient.connect("127.0.0.1", port)
        carol = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            assert (await alice.login("alice", "pw"))["ok"] is True
            assert (await bob.login("bob", "pw"))["ok"] is True
            assert (await carol.login("carol", "pw"))["ok"] is True

            # Alice & Bob join room_a -> receive identical 32-byte key
            await alice.send({"type": "join_room", "payload": {"room": "room_a"}})
            j_alice = await alice.recv_until(lambda m: m.get("type") == "join_room_ok")
            await bob.send({"type": "join_room", "payload": {"room": "room_a"}})
            j_bob = await bob.recv_until(lambda m: m.get("type") == "join_room_ok")

            assert "media_key_b64" in j_alice
            assert "media_key_b64" in j_bob
            key_a_alice = base64.b64decode(j_alice["media_key_b64"])
            key_a_bob = base64.b64decode(j_bob["media_key_b64"])
            assert len(key_a_alice) == 32
            assert key_a_alice == key_a_bob
            assert room_mgr.get_room_media_key("room_a") == key_a_alice

            # Carol joins room_b -> receives a DIFFERENT 32-byte key
            await carol.send({"type": "join_room", "payload": {"room": "room_b"}})
            j_carol = await carol.recv_until(lambda m: m.get("type") == "join_room_ok")
            key_b = base64.b64decode(j_carol["media_key_b64"])
            assert len(key_b) == 32
            assert key_b != key_a_alice

            # Alice & Bob both leave room_a -> room_a empties and key is purged
            await alice.send({"type": "leave_room", "payload": {}})
            await alice.recv_until(lambda m: m.get("type") == "leave_room_ok")
            await bob.send({"type": "leave_room", "payload": {}})
            await bob.recv_until(lambda m: m.get("type") == "leave_room_ok")

            assert "room_a" not in tcp_state.rooms
            assert "room_a" not in tcp_state.room_keys
            assert room_mgr.get_room_media_key("room_a") is None

            # Recreating/rejoining room_a issues a freshly rotated key
            await alice.send({"type": "join_room", "payload": {"room": "room_a"}})
            j_alice_2 = await alice.recv_until(lambda m: m.get("type") == "join_room_ok")
            key_a_rotated = base64.b64decode(j_alice_2["media_key_b64"])
            assert len(key_a_rotated) == 32
            assert key_a_rotated != key_a_alice
        finally:
            await alice.close()
            await bob.close()
            await carol.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


# ============================================================================
# 3. VoiceChatClient Encrypted TX/RX Round-Trip & Tamper Rejection
# ============================================================================

def test_voice_chat_encrypted_tx_rx_roundtrip_and_tamper_drops():
    key = generate_session_key()
    wrong_key = generate_session_key()

    # Exact 640B PCM frame (20ms 16kHz mono int16) with distinct pattern
    pcm_frame = struct.pack("<320h", *[(i * 73) % 12000 - 6000 for i in range(320)])

    # --- TX captures raw wire packet ---
    sent_wire: List[bytes] = []
    sent_evt = threading.Event()

    class FakeMic:
        def __init__(self) -> None:
            self.reads = 0

        def read(self, _samples: int, exception_on_overflow: bool = False) -> bytes:
            self.reads += 1
            if self.reads == 1:
                return pcm_frame
            time.sleep(0.05)
            return b""

    class CaptureSock:
        def sendto(self, data: bytes, _addr: Tuple[str, int]) -> int:
            parsed = parse_hph1(data)
            if parsed and parsed[0] == MSG_VOICE:
                sent_wire.append(data)
                sent_evt.set()
            return len(data)

        def close(self) -> None:
            pass

    tx_vc = VoiceChatClient.__new__(VoiceChatClient)
    tx_vc.host = "127.0.0.1"
    tx_vc.port = 9999
    tx_vc.sock = CaptureSock()  # type: ignore[assignment]
    tx_vc.room = "sec_voice"
    tx_vc.user = "alice"
    tx_vc.media_key = key
    tx_vc._alive = True
    tx_vc._seq = 0
    tx_vc.mic_enabled = True
    tx_vc.mic_gain = 1.0
    tx_vc.agc_enabled = False  # 1:1 passthrough so expected PCM is exact (modulo DC removal)
    tx_vc._agc_state = voice_chat.AGCState()
    tx_vc._mic = FakeMic()
    tx_vc._mic_lock = threading.Lock()
    tx_vc.on_error = None

    expected_pcm = voice_chat.process_mic_pcm(
        pcm_frame,
        state=voice_chat.AGCState(),
        mic_gain=1.0,
        agc_enabled=False,
    )

    tx_thread = threading.Thread(target=tx_vc._tx_loop, daemon=True)
    tx_thread.start()
    try:
        assert sent_evt.wait(timeout=1.5), "TX did not emit encrypted MSG_VOICE packet"
    finally:
        tx_vc._alive = False
        tx_thread.join(timeout=1.0)

    wire_pkt = sent_wire[0]
    parsed = parse_hph1(wire_pkt)
    assert parsed is not None
    mtype, room, user, seq, wire_payload = parsed
    assert (mtype, room, user, seq) == (MSG_VOICE, "sec_voice", "alice", 1)
    # Wire payload MUST NOT contain plaintext PCM
    assert expected_pcm not in wire_pkt
    assert pcm_frame not in wire_pkt
    assert len(wire_payload) == len(expected_pcm) + 28

    # --- RX with matching key decrypts valid packet and drops all forged/tampered variants ---
    played: List[bytes] = []
    played_evt = threading.Event()

    class FakeSpeaker:
        def write(self, data: bytes) -> None:
            played.append(data)
            played_evt.set()

    rx_sock = _make_udp_socket(timeout=0.15)
    injector = _make_udp_socket()
    rx_errors: List[str] = []

    rx_vc = VoiceChatClient.__new__(VoiceChatClient)
    rx_vc.host = "127.0.0.1"
    rx_vc.port = 9999
    rx_vc.sock = rx_sock
    rx_vc.room = "sec_voice"
    rx_vc.user = "bob"
    rx_vc.media_key = key
    rx_vc._alive = True
    rx_vc._spk = FakeSpeaker()
    rx_vc._spk_lock = threading.Lock()
    rx_vc.volume_playback = 1.0
    rx_vc.on_error = rx_errors.append

    rx_thread = threading.Thread(target=rx_vc._rx_loop, daemon=True)
    rx_thread.start()
    try:
        target = rx_sock.getsockname()

        # 1) Plaintext packet (unencrypted) -> MUST be dropped
        plain_pkt = pack_hph1(MSG_VOICE, "sec_voice", "alice", 2, expected_pcm)
        injector.sendto(plain_pkt, target)

        # 2) Wrong-key encrypted packet -> MUST be dropped
        wrong_aad = voice_chat._media_aad(MSG_VOICE, "sec_voice", "alice", 3)
        wrong_blob = aes_encrypt(expected_pcm, wrong_key, aad=wrong_aad)
        injector.sendto(pack_hph1(MSG_VOICE, "sec_voice", "alice", 3, wrong_blob), target)

        # 3) Bit-flipped ciphertext -> MUST be dropped
        flipped = bytearray(wire_pkt)
        flipped[-1] ^= 0xFF
        injector.sendto(bytes(flipped), target)

        # 4) Tampered header (seq changed from 1 -> 99 -> AAD mismatch) -> MUST be dropped
        tampered_hdr_pkt = pack_hph1(MSG_VOICE, "sec_voice", "alice", 99, wire_payload)
        injector.sendto(tampered_hdr_pkt, target)

        time.sleep(0.15)
        assert played == [], f"Tampered/unencrypted packets must be dropped, got {len(played)}"

        # 5) Valid encrypted packet -> plays exact PCM
        injector.sendto(wire_pkt, target)
        assert played_evt.wait(timeout=1.5), "Valid encrypted voice packet was not played"
        assert played == [expected_pcm]
        assert rx_errors == []
    finally:
        rx_vc._alive = False
        rx_sock.close()
        injector.close()
        rx_thread.join(timeout=1.0)


# ============================================================================
# 4. Video Encrypted Fragmentation (MTU <= 1200B), Reassembler & Live UDPServer
# ============================================================================

def test_video_encrypted_fragmentation_reassembler_and_live_udp_server():
    key = generate_session_key()
    wrong_key = generate_session_key()

    # 15 KB JPEG payload with a 36-byte plaintext sentinel (avoids 2-byte random ciphertext collisions)
    jpeg_sentinel = b"\xff\xd8\xff\xe0HPH_PLAINTEXT_JPEG_SENTINEL_1234"
    fake_jpeg = jpeg_sentinel + os.urandom(15 * 1024 - len(jpeg_sentinel) - 2) + b"\xff\xd9"
    assert len(fake_jpeg) == 15 * 1024

    packets = fragment_frame(
        "room_enc",
        "alice",
        frame_id=7,
        jpeg_bytes=fake_jpeg,
        start_seq=100,
        mtu=MTU_LIMIT,
        media_key=key,
    )
    assert len(packets) >= 14
    for idx, pkt in enumerate(packets):
        assert len(pkt) <= MTU_LIMIT, f"Encrypted packet exceeded MTU {MTU_LIMIT}B: {len(pkt)}B"
        parsed = parse_hph1(pkt)
        assert parsed is not None
        _, _, _, _, payload = parsed
        assert jpeg_sentinel not in payload, "Encrypted video wire payload leaked plaintext JPEG bytes"
        assert payload[:8] != struct.pack("!IHH", 7, idx, len(packets))

    # --- Unit check FrameReassembler rejection & dropped_invalid counter ---
    reasm = FrameReassembler(timeout=0.5)
    t0 = 200.0

    # Plaintext video packet fed when media_key is set -> dropped_invalid += 1
    plain_pkts = fragment_frame("room_enc", "alice", frame_id=1, jpeg_bytes=fake_jpeg[:500], mtu=MTU_LIMIT)
    inv0 = reasm.dropped_invalid
    assert reasm.feed_packet(plain_pkts[0], expected_room="room_enc", self_user="bob", now=t0, media_key=key) is None
    assert reasm.dropped_invalid == inv0 + 1

    # Wrong key -> dropped_invalid += 1
    wrong_pkts = fragment_frame(
        "room_enc", "alice", frame_id=2, jpeg_bytes=fake_jpeg[:500], mtu=MTU_LIMIT, media_key=wrong_key
    )
    assert reasm.feed_packet(wrong_pkts[0], expected_room="room_enc", self_user="bob", now=t0, media_key=key) is None
    assert reasm.dropped_invalid == inv0 + 2

    # Tampered HPH1 header (seq modified -> AAD mismatch) -> dropped_invalid += 1
    p_mtype, p_room, p_user, p_seq, p_payload = parse_hph1(packets[0])
    tampered_pkt = pack_hph1(p_mtype, p_room, p_user, p_seq + 555, p_payload)
    assert reasm.feed_packet(tampered_pkt, expected_room="room_enc", self_user="bob", now=t0, media_key=key) is None
    assert reasm.dropped_invalid == inv0 + 3

    # Valid encrypted packets reassemble byte-for-byte
    result = None
    for pkt in packets:
        res = reasm.feed_packet(pkt, expected_room="room_enc", self_user="bob", now=t0, media_key=key)
        if res is not None:
            result = res
    assert result == ("alice", fake_jpeg)

    # --- Live integration: UDPServer(require_auth=True) + VideoCallClient(media_key=key) ---
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0, require_auth=True)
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

        receiver.start("room_enc", "bob", cam_enabled=False, token=bob_tok, media_key=key)
        vid_addr = ("127.0.0.1", srv.video.port)
        sender_sock.sendto(pack_hph1(MSG_JOIN, "room_enc", "alice", 0, alice_tok), vid_addr)
        time.sleep(0.08)

        # Send a wrong-key packet first to confirm receiver drops it silently
        for wp in wrong_pkts:
            sender_sock.sendto(wp, vid_addr)
        time.sleep(0.08)
        assert got_frames == []
        assert receiver._reassembler.dropped_invalid >= 1

        # Send valid encrypted 15 KB JPEG fragments through zero-crypto UDPServer
        for pkt in packets:
            sender_sock.sendto(pkt, vid_addr)

        assert frame_evt.wait(timeout=2.0), "Encrypted frame was not reassembled via live UDPServer"
        assert got_frames == [("alice", fake_jpeg)]
    finally:
        receiver.stop()
        sender_sock.close()
        srv.stop()


# ============================================================================
# 5. MeetingApp & RoomView media_key Storage, Forwarding & Cleanup
# ============================================================================

def test_meeting_app_and_room_view_media_key_lifecycle(monkeypatch, tk_host):
    voice_starts: List[Tuple[str, str, bool, Optional[str], Optional[bytes]]] = []
    video_starts: List[Tuple[str, str, bool, Optional[str], Optional[bytes]]] = []

    class FakeVoiceClient:
        def __init__(self, host, port, on_error=None):
            self.host = host
            self.port = port
            self.mic_enabled = False

        def start(self, room, user, mic_enabled=False, token=None, media_key=None):
            self.mic_enabled = bool(mic_enabled)
            voice_starts.append((room, user, mic_enabled, token, media_key))

        def stop(self):
            pass

    class FakeVideoClient:
        def __init__(self, host, port, on_remote_frame=None, on_local_frame=None, on_error=None):
            self.host = host
            self.port = port
            self.cam_visible = False

        def start(self, room, user, cam_enabled=False, token=None, media_key=None):
            video_starts.append((room, user, cam_enabled, token, media_key))

        def set_cam_enabled(self, enabled):
            self.cam_visible = bool(enabled)
            return self.cam_visible

        def stop(self):
            pass

    monkeypatch.setattr(voice_chat, "VoiceChatClient", FakeVoiceClient)
    monkeypatch.setattr(gui_room, "VideoCallClient", FakeVideoClient)

    app = MeetingApp.__new__(MeetingApp)
    app.client = type(
        "FakeTCP",
        (),
        {
            "host": "127.0.0.1",
            "port": 8888,
            "sock": None,
            "aes_key": None,
            "close": lambda self: None,
            "send": lambda self, obj: None,
        },
    )()
    app.username = "enc_user"
    app.token = "tok-abc"
    app.room = None
    app.media_key = None
    app.current_view = "LobbyView"
    app.voice = None
    app.mic_on = False
    app.mic_gain = 1.8
    app.playback_volume = 1.5
    app.views = {}
    app._last_voice_error = None
    app.show = lambda name: setattr(app, "current_view", name)

    rv = gui_room.RoomView(tk_host, app=app)
    app.views["RoomView"] = rv

    key = generate_session_key()
    key_b64 = base64.b64encode(key).decode()

    # 1) join_room_ok stores media_key and forwards it to VoiceChatClient & VideoCallClient
    app._handle_message(
        {
            "type": "join_room_ok",
            "ok": True,
            "room": "enc_room",
            "users": ["enc_user"],
            "media_key_b64": key_b64,
        }
    )
    assert app.room == "enc_room"
    assert app.media_key == key
    assert voice_starts[-1] == ("enc_room", "enc_user", False, "tok-abc", key)
    assert video_starts[-1] == ("enc_room", "enc_user", False, "tok-abc", key)

    # 2) toggle_mic & _toggle_cam on fresh media clients also forward media_key
    app.voice = None
    app.mic_on = False
    assert app.toggle_mic() is True
    assert voice_starts[-1] == ("enc_room", "enc_user", True, "tok-abc", key)

    rv.stop_media()
    rv._toggle_cam()
    assert video_starts[-1] == ("enc_room", "enc_user", False, "tok-abc", key)
    rv.stop_media()

    # 3) leave_room clears media_key
    app.leave_room()
    assert app.room is None
    assert app.media_key is None

    # 4) leave_room_ok clears media_key
    app.room = "enc_room"
    app.media_key = key
    app._handle_message({"type": "leave_room_ok", "ok": True, "room": "enc_room"})
    assert app.room is None
    assert app.media_key is None

    # 5) _disconnected clears media_key
    app.room = "enc_room"
    app.media_key = key
    app._handle_message({"type": "_disconnected", "error": "EOF"})
    assert app.media_key is None

    # 6) do_logout clears media_key
    app.room = "enc_room"
    app.media_key = key
    app.do_logout()
    assert app.media_key is None
