"""TDD tests for TLS helpers (`server/tls.py`) and UDP session-token authentication."""
from __future__ import annotations

import asyncio
import socket
import ssl
import time
from pathlib import Path
from typing import List, Tuple

import pytest

import server.auth as server_auth
from media.video_call import (
    MSG_JOIN,
    MSG_KEEPALIVE,
    MSG_LEAVE,
    MSG_VIDEO,
    MSG_VOICE,
    VideoCallClient,
    fragment_frame,
)
from media.video_call import _pack as pack_hph1
from media.video_call import _parse as parse_hph1
from media.voice_chat import VoiceChatClient
from server.udp_server import UDPServer


def _make_udp_socket(timeout: float = 0.4) -> socket.socket:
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
# 1. TLS Helper Tests (`server/tls.py`)
# ============================================================================


def test_tls_generate_cert_and_context_validation(tmp_path: Path):
    from server.tls import (
        create_client_ssl_context,
        create_server_ssl_context,
        generate_self_signed_cert,
    )

    cert_file = tmp_path / "certs" / "server.crt"
    key_file = tmp_path / "certs" / "server.key"

    returned_cert, returned_key = generate_self_signed_cert(
        cert_file,
        key_file,
        common_name="localhost",
        san_dns=("localhost",),
        san_ips=("127.0.0.1",),
    )
    assert returned_cert == cert_file
    assert returned_key == key_file
    assert cert_file.exists() and cert_file.read_bytes().startswith(b"-----BEGIN CERTIFICATE-----")
    assert key_file.exists() and b"PRIVATE KEY-----" in key_file.read_bytes()

    server_ctx = create_server_ssl_context(str(cert_file), str(key_file))
    assert isinstance(server_ctx, ssl.SSLContext)
    assert server_ctx.minimum_version == ssl.TLSVersion.TLSv1_2

    client_ctx = create_client_ssl_context(cafile=str(cert_file), insecure=False)
    assert client_ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert client_ctx.verify_mode == ssl.CERT_REQUIRED

    insecure_ctx = create_client_ssl_context(insecure=True)
    assert insecure_ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    assert insecure_ctx.check_hostname is False
    assert insecure_ctx.verify_mode == ssl.CERT_NONE

    with pytest.raises(ValueError):
        create_server_ssl_context("", str(key_file))
    with pytest.raises(ValueError):
        create_server_ssl_context(str(cert_file), "")
    with pytest.raises(FileNotFoundError):
        create_server_ssl_context(str(tmp_path / "missing.crt"), str(key_file))
    with pytest.raises(FileNotFoundError):
        create_server_ssl_context(str(cert_file), str(tmp_path / "missing.key"))


def test_tls_real_loopback_handshake_verified_insecure_and_untrusted(tmp_path: Path):
    from server.tls import (
        create_client_ssl_context,
        create_server_ssl_context,
        generate_self_signed_cert,
    )

    cert_file, key_file = generate_self_signed_cert(
        tmp_path / "server.crt",
        tmp_path / "server.key",
        common_name="localhost",
        san_dns=("localhost",),
        san_ips=("127.0.0.1",),
    )
    server_ctx = create_server_ssl_context(str(cert_file), str(key_file))

    async def _run() -> None:
        async def echo_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                data = await reader.readexactly(4)
                writer.write(data[::-1])
                await writer.drain()
            finally:
                writer.close()
                await writer.wait_closed()

        srv = await asyncio.start_server(echo_handler, "127.0.0.1", 0, ssl=server_ctx)
        port = srv.sockets[0].getsockname()[1]
        try:
            # 1) Untrusted CA with insecure=False MUST fail verification
            untrusted_ctx = create_client_ssl_context(cafile=None, insecure=False)
            with pytest.raises(ssl.SSLCertVerificationError):
                await asyncio.open_connection(
                    "127.0.0.1", port, ssl=untrusted_ctx, server_hostname="localhost"
                )

            # 2) Trusted CA (cafile=cert_file) MUST succeed
            trusted_ctx = create_client_ssl_context(cafile=str(cert_file), insecure=False)
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", port, ssl=trusted_ctx, server_hostname="localhost"
            )
            writer.write(b"ping")
            await writer.drain()
            assert await reader.readexactly(4) == b"gnip"
            writer.close()
            await writer.wait_closed()

            # 3) insecure=True MUST succeed without cafile
            insecure_ctx = create_client_ssl_context(insecure=True)
            reader2, writer2 = await asyncio.open_connection(
                "127.0.0.1", port, ssl=insecure_ctx
            )
            writer2.write(b"abcd")
            await writer2.drain()
            assert await reader2.readexactly(4) == b"dcba"
            writer2.close()
            await writer2.wait_closed()
        finally:
            srv.close()
            await srv.wait_closed()

    asyncio.run(_run())


# ============================================================================
# 2. UDP Server Session Token Authentication Tests
# ============================================================================


def test_udp_auth_rejects_empty_and_invalid_join_tokens():
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0, require_auth=True)
    srv.voice.start()
    srv.video.start()
    s_bad = _make_udp_socket()
    s_alice = _make_udp_socket()
    try:
        v_addr = ("127.0.0.1", srv.voice.port)
        tok_alice, _ = server_auth.create_session("alice")

        # Empty token and wrong token must NOT join room
        s_bad.sendto(pack_hph1(MSG_JOIN, "room1", "mallory", 0, b""), v_addr)
        s_bad.sendto(pack_hph1(MSG_JOIN, "room1", "mallory", 1, b"wrong-token"), v_addr)
        s_bad.sendto(pack_hph1(MSG_KEEPALIVE, "room1", "alice", 2, b"wrong-token"), v_addr)
        s_bad.sendto(pack_hph1(MSG_JOIN, "room1", "alice", 3, b"\xff\xfe"), v_addr)
        time.sleep(0.06)
        assert srv.voice.rooms == {}

        # Valid join for Alice
        s_alice.sendto(pack_hph1(MSG_JOIN, "room1", "alice", 0, tok_alice.encode("utf-8")), v_addr)
        time.sleep(0.06)
        assert s_alice.getsockname() in srv.voice.rooms["room1"].users

        # Unauthenticated s_bad cannot send media to Alice and does not receive Alice's media
        s_bad.sendto(pack_hph1(MSG_VOICE, "room1", "mallory", 4, b"noise"), v_addr)
        assert _recv_all_available(s_alice, wait=0.1) == []

        s_alice.sendto(pack_hph1(MSG_VOICE, "room1", "alice", 5, b"hello"), v_addr)
        assert _recv_all_available(s_bad, wait=0.1) == []
    finally:
        s_bad.close()
        s_alice.close()
        srv.stop()


def test_udp_auth_valid_relay_spoofing_revocation_and_forged_leave():
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0, require_auth=True)
    srv.voice.start()
    srv.video.start()
    s_alice = _make_udp_socket()
    s_bob = _make_udp_socket()
    try:
        v_addr = ("127.0.0.1", srv.voice.port)
        vid_addr = ("127.0.0.1", srv.video.port)

        tok_alice, _ = server_auth.create_session("alice")
        tok_bob, _ = server_auth.create_session("bob")

        # Join voice and video with valid session tokens
        for dst in (v_addr, vid_addr):
            s_alice.sendto(pack_hph1(MSG_JOIN, "r1", "alice", 0, tok_alice.encode("utf-8")), dst)
            s_bob.sendto(pack_hph1(MSG_JOIN, "r1", "bob", 0, tok_bob.encode("utf-8")), dst)
        time.sleep(0.06)

        # 1) Valid voice & video relay works
        voice_pkt = pack_hph1(MSG_VOICE, "r1", "alice", 1, b"pcm_data")
        s_alice.sendto(voice_pkt, v_addr)
        assert _recv_all_available(s_bob, wait=0.25) == [voice_pkt]

        video_pkt = pack_hph1(MSG_VIDEO, "r1", "alice", 2, b"vid_frag")
        s_alice.sendto(video_pkt, vid_addr)
        assert _recv_all_available(s_bob, wait=0.25) == [video_pkt]

        # 2) Username spoofing: Alice tries to send MSG_VOICE claiming user="bob" -> dropped!
        spoof_pkt = pack_hph1(MSG_VOICE, "r1", "bob", 3, b"spoofed_audio")
        s_alice.sendto(spoof_pkt, v_addr)
        assert _recv_all_available(s_bob, wait=0.12) == []

        # 3) Forged MSG_LEAVE with empty or wrong token MUST NOT remove Alice
        s_alice.sendto(pack_hph1(MSG_LEAVE, "r1", "alice", 4, b""), v_addr)
        s_alice.sendto(pack_hph1(MSG_LEAVE, "r1", "alice", 5, b"bad-token"), v_addr)
        s_alice.sendto(pack_hph1(MSG_LEAVE, "r1", "bob", 6, tok_bob.encode("utf-8")), v_addr)
        time.sleep(0.06)
        assert s_alice.getsockname() in srv.voice.rooms["r1"].users
        assert s_bob.getsockname() in srv.voice.rooms["r1"].users

        # 4) Revocation: end_session("alice") -> next media packet immediately dropped & addr removed
        server_auth.end_session("alice")
        revoked_pkt = pack_hph1(MSG_VOICE, "r1", "alice", 7, b"after_logout")
        s_alice.sendto(revoked_pkt, v_addr)
        assert _recv_all_available(s_bob, wait=0.15) == []
        assert s_alice.getsockname() not in srv.voice.rooms["r1"].users
        assert s_alice.getsockname() not in srv.voice.rooms["r1"].tokens

        # 5) Valid MSG_LEAVE removes Bob cleanly even if TCP session was just ended
        server_auth.end_session("bob")
        s_bob.sendto(pack_hph1(MSG_LEAVE, "r1", "bob", 8, tok_bob.encode("utf-8")), v_addr)
        time.sleep(0.06)
        assert "r1" not in srv.voice.rooms
    finally:
        s_alice.close()
        s_bob.close()
        srv.stop()


def test_udp_require_auth_false_allows_unauth_join_but_blocks_user_spoofing():
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0, require_auth=False)
    srv.voice.start()
    s_alice = _make_udp_socket()
    s_bob = _make_udp_socket()
    try:
        v_addr = ("127.0.0.1", srv.voice.port)
        s_alice.sendto(pack_hph1(MSG_JOIN, "r1", "alice", 0, b""), v_addr)
        s_bob.sendto(pack_hph1(MSG_JOIN, "r1", "bob", 0, b""), v_addr)
        time.sleep(0.06)

        good_pkt = pack_hph1(MSG_VOICE, "r1", "alice", 1, b"ok")
        s_alice.sendto(good_pkt, v_addr)
        assert _recv_all_available(s_bob, wait=0.25) == [good_pkt]

        spoof_pkt = pack_hph1(MSG_VOICE, "r1", "bob", 2, b"spoof")
        s_alice.sendto(spoof_pkt, v_addr)
        assert _recv_all_available(s_bob, wait=0.12) == []
    finally:
        s_alice.close()
        s_bob.close()
        srv.stop()


# ============================================================================
# 3. End-to-End VideoCallClient & VoiceChatClient Token Tests
# ============================================================================


def test_video_call_client_end_to_end_with_udp_auth():
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0, require_auth=True)
    srv.video.start()

    tok_alice, _ = server_auth.create_session("alice")
    tok_bob, _ = server_auth.create_session("bob")

    received: List[Tuple[str, bytes]] = []
    got_frame = False

    def on_remote(user: str, jpeg_bytes: bytes) -> None:
        nonlocal got_frame
        received.append((user, jpeg_bytes))
        got_frame = True

    client_bob = VideoCallClient("127.0.0.1", srv.video.port, on_remote_frame=on_remote)
    s_alice = _make_udp_socket()
    try:
        client_bob.start("meeting1", "bob", cam_enabled=False, token=tok_bob)
        s_alice.sendto(
            pack_hph1(MSG_JOIN, "meeting1", "alice", 0, tok_alice.encode("utf-8")),
            ("127.0.0.1", srv.video.port),
        )
        time.sleep(0.08)

        # Verify Bob joined authenticated UDP server
        assert "meeting1" in srv.video.rooms
        assert any(u == "bob" for u in srv.video.rooms["meeting1"].users.values())

        # Alice sends a fragmented JPEG frame; Bob's VideoCallClient reassembles & delivers it
        fake_jpeg = b"\xff\xd8" + (b"X" * 3000) + b"\xff\xd9"
        for pkt in fragment_frame("meeting1", "alice", frame_id=1, jpeg_bytes=fake_jpeg):
            s_alice.sendto(pkt, ("127.0.0.1", srv.video.port))

        deadline = time.monotonic() + 1.0
        while not got_frame and time.monotonic() < deadline:
            time.sleep(0.02)

        assert received == [("alice", fake_jpeg)]

        # Stop Bob -> sends authenticated MSG_LEAVE -> removed from room immediately
        client_bob.stop()
        time.sleep(0.08)
        rs = srv.video.rooms.get("meeting1")
        assert rs is None or "bob" not in rs.users.values()
    finally:
        client_bob.stop()
        s_alice.close()
        srv.stop()


def test_voice_chat_client_sends_token_and_handles_new_without_token():
    # Verify __new__ without token attribute still handles stop() safely without AttributeError
    sent_pkts: List[bytes] = []

    class _FakeSock:
        def sendto(self, data: bytes, addr) -> int:
            sent_pkts.append(data)
            return len(data)

        def close(self) -> None:
            pass

    c_bare = VoiceChatClient.__new__(VoiceChatClient)
    c_bare.host = "127.0.0.1"
    c_bare.port = 9999
    c_bare.room = "r1"
    c_bare.user = "alice"
    c_bare._alive = False
    c_bare.mic_enabled = False
    c_bare.sock = _FakeSock()
    c_bare._tx_thread = None
    c_bare._rx_thread = None
    c_bare._mic_lock = __import__("threading").Lock()
    c_bare._spk_lock = __import__("threading").Lock()
    c_bare._pa_lock = __import__("threading").Lock()
    c_bare._mic = None
    c_bare._spk = None
    c_bare._pa = None
    c_bare.stop()

    assert len(sent_pkts) == 1
    parsed = parse_hph1(sent_pkts[0])
    assert parsed is not None
    assert parsed[0] == MSG_LEAVE
    assert parsed[4] == b""

    # Verify VoiceChatClient with token sends token in MSG_JOIN, MSG_KEEPALIVE, MSG_LEAVE
    srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0, require_auth=True)
    srv.voice.start()
    tok_alice, _ = server_auth.create_session("alice")

    c_auth = VoiceChatClient.__new__(VoiceChatClient)
    c_auth.host = "127.0.0.1"
    c_auth.port = srv.voice.port
    c_auth.sock = _make_udp_socket()
    c_auth.room = "default"
    c_auth.user = "user"
    c_auth.token = ""
    c_auth._alive = False
    c_auth._seq = 0
    c_auth._tx_thread = None
    c_auth._rx_thread = None
    c_auth._pa = None
    c_auth._mic = None
    c_auth._spk = None
    c_auth._pa_lock = __import__("threading").Lock()
    c_auth._mic_lock = __import__("threading").Lock()
    c_auth._spk_lock = __import__("threading").Lock()
    c_auth.mic_enabled = False
    c_auth.mic_gain = 1.0
    c_auth.volume_playback = 1.0
    c_auth.agc_enabled = False
    c_auth.on_error = None
    c_auth._open_speaker = lambda: None
    try:
        c_auth.start("r_voice", "alice", mic_enabled=False, token=tok_alice)
        time.sleep(0.08)
        assert "r_voice" in srv.voice.rooms
        assert any(u == "alice" for u in srv.voice.rooms["r_voice"].users.values())
        c_auth.stop()
        time.sleep(0.08)
        assert "r_voice" not in srv.voice.rooms
    finally:
        c_auth.stop()
        srv.stop()
