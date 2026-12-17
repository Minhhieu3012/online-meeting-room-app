"""Integration tests for WebSocket ⇄ TCP & UDP Gateway and main.py host resolution."""
from __future__ import annotations

import asyncio
import json
import socket
import subprocess
import sys

import pytest
import websockets

import server.auth as server_auth
import server.tcp_state as tcp_state
from gateway.ws_gateway import CHANNEL_VIDEO, CHANNEL_VOICE, Gateway
from main import HPHMeetingSystem
from media.voice_chat import (
    MSG_JOIN,
    MSG_VIDEO,
    MSG_VOICE,
)
from media.voice_chat import _pack as pack_hph1
from server.tls import (
    create_client_ssl_context,
    create_server_ssl_context,
    generate_self_signed_cert,
)
from server.udp_server import UDPServer
from tests.conftest import PROJECT_ROOT, AsyncTCPTestClient, start_test_tcp_server


def test_gateway_import_has_zero_deprecation_warnings():
    """Importing gateway.ws_gateway must raise zero DeprecationWarnings on websockets 15.x."""
    proc = subprocess.run(
        [
            sys.executable,
            "-W",
            "error::DeprecationWarning",
            "-c",
            "import gateway, gateway.ws_gateway; print('OK')",
        ],
        cwd=str(PROJECT_ROOT),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"DeprecationWarning or import error:\nSTDOUT: {proc.stdout}\nSTDERR: {proc.stderr}"
    assert "OK" in proc.stdout


def test_gateway_ws_to_tcp_and_udp_end_to_end_with_0_0_0_0_host():
    async def scenario():
        # Start TCP server on 0.0.0.0 (ephemeral port)
        tcp_srv, tcp_port = await start_test_tcp_server(host="0.0.0.0", port=0)

        # Start UDP server on 0.0.0.0 (ephemeral ports)
        udp_srv = UDPServer(host="0.0.0.0", voice_port=0, video_port=0)
        udp_srv.voice.start()
        udp_srv.video.start()

        # Start Gateway with host="0.0.0.0" AND tcp_host="0.0.0.0" AND udp_host="0.0.0.0"
        # Verifies Windows 0.0.0.0 -> 127.0.0.1 upstream connect fix!
        gw = Gateway(
            tcp_host="0.0.0.0",
            tcp_port=tcp_port,
            web_port=0,
            host="0.0.0.0",
            udp_host="0.0.0.0",
            udp_voice_port=udp_srv.voice.port,
            udp_video_port=udp_srv.video.port,
        )
        assert gw.tcp_host == "127.0.0.1"
        assert gw.udp_host == "127.0.0.1"

        gw_task = asyncio.create_task(gw.start())
        # Wait until gateway binds its ephemeral port
        for _ in range(50):
            if gw._server is not None and gw.web_port != 0:
                break
            await asyncio.sleep(0.02)
        assert gw.web_port != 0

        tcp_peer = await AsyncTCPTestClient.connect("127.0.0.1", tcp_port)
        udp_voice_peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_video_peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_voice_peer.bind(("127.0.0.1", 0))
        udp_video_peer.bind(("127.0.0.1", 0))
        udp_voice_peer.settimeout(1.5)
        udp_video_peer.settimeout(1.5)

        try:
            # 1) Native TCP peer logs in
            assert (await tcp_peer.login("tcp_bob", "bob@example.com"))["ok"] is True

            # 2) WebSocket client connects, logs in, creates room, joins room, chats with TCP peer
            ws_url = f"ws://127.0.0.1:{gw.web_port}"
            async with websockets.connect(ws_url) as ws:
                await ws.send(json.dumps({"type": "login", "payload": {"username": "ws_alice", "password": "pw"}}))
                login_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert login_resp["ok"] is True
                assert login_resp["type"] == "login_ok"
                assert login_resp["username"] == "ws_alice"
                assert "aes_key_b64" in login_resp

                # Duplicate login over WS after login_ok must be sent encrypted and rejected cleanly
                await ws.send(json.dumps({"type": "login", "payload": {"username": "ws_alice", "password": "pw"}}))
                dup_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert dup_resp["ok"] is False

                # Create room & join room via WS (gateway transparently encrypts with AES-256-GCM)
                await ws.send(json.dumps({"type": "create_room", "payload": {"room": "gw_room"}}))
                c_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert c_resp["type"] == "create_room_ok" and c_resp["room"] == "gw_room"

                await ws.send(json.dumps({"type": "join_room", "payload": {"room": "gw_room"}}))
                # Drain optional rooms push until join_room_ok
                join_resp = None
                for _ in range(5):
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    if m.get("type") == "join_room_ok":
                        join_resp = m
                        break
                assert join_resp is not None and join_resp["users"] == ["ws_alice"]

                # Native TCP peer joins gw_room and exchanges bidirectional chat with WS client
                await tcp_peer.send({"type": "join_room", "payload": {"room": "gw_room"}})
                await tcp_peer.recv_until(lambda m: m.get("type") == "join_room_ok")

                # WS -> TCP chat
                await ws.send(json.dumps({"type": "chat", "payload": {"text": "hello from ws"}}))
                got_tcp = await tcp_peer.recv_until(lambda m: m.get("type") == "chat")
                assert got_tcp["from"] == "ws_alice"
                assert got_tcp["payload"]["text"] == "hello from ws"

                # TCP -> WS chat
                await tcp_peer.send({"type": "chat", "payload": {"text": "hello from tcp"}})
                got_ws = None
                for _ in range(5):
                    raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                    if isinstance(raw, str):
                        m = json.loads(raw)
                        if m.get("type") == "chat":
                            got_ws = m
                            break
                assert got_ws is not None
                assert got_ws["from"] == "tcp_bob"
                assert got_ws["payload"]["text"] == "hello from tcp"

                # 3) Binary UDP Voice Relay (0x01) — pass real login session tokens
                assert tcp_peer.token
                tcp_bob_tok = tcp_peer.token.encode("utf-8")
                ws_alice_tok = login_resp["token"].encode("utf-8")

                udp_voice_peer.sendto(
                    pack_hph1(MSG_JOIN, "gw_room", "tcp_bob", 0, tcp_bob_tok),
                    ("127.0.0.1", udp_srv.voice.port),
                )
                await ws.send(bytes([CHANNEL_VOICE]) + pack_hph1(MSG_JOIN, "gw_room", "ws_alice", 0, ws_alice_tok))
                await asyncio.sleep(0.08)

                ws_voice_pkt = pack_hph1(MSG_VOICE, "gw_room", "ws_alice", 1, b"ws_voice_pcm")
                await ws.send(bytes([CHANNEL_VOICE]) + ws_voice_pkt)
                relayed_voice, _ = await asyncio.to_thread(udp_voice_peer.recvfrom, 65535)
                assert relayed_voice == ws_voice_pkt

                # Reverse direction: UDP peer -> WS binary 0x01
                peer_voice_pkt = pack_hph1(MSG_VOICE, "gw_room", "tcp_bob", 2, b"peer_voice_pcm")
                udp_voice_peer.sendto(peer_voice_pkt, ("127.0.0.1", udp_srv.voice.port))
                ws_bin_voice = None
                for _ in range(5):
                    frame = await asyncio.wait_for(ws.recv(), timeout=2.0)
                    if isinstance(frame, bytes):
                        ws_bin_voice = frame
                        break
                assert ws_bin_voice == bytes([CHANNEL_VOICE]) + peer_voice_pkt

                # 4) Binary UDP Video Relay (0x02)
                udp_video_peer.sendto(
                    pack_hph1(MSG_JOIN, "gw_room", "tcp_bob", 0, tcp_bob_tok),
                    ("127.0.0.1", udp_srv.video.port),
                )
                await ws.send(bytes([CHANNEL_VIDEO]) + pack_hph1(MSG_JOIN, "gw_room", "ws_alice", 0, ws_alice_tok))
                await asyncio.sleep(0.08)

                ws_video_pkt = pack_hph1(MSG_VIDEO, "gw_room", "ws_alice", 1, b"\x00\x00\x00\x01\x00\x00\x00\x01jpgdata")
                await ws.send(bytes([CHANNEL_VIDEO]) + ws_video_pkt)
                relayed_video, _ = await asyncio.to_thread(udp_video_peer.recvfrom, 65535)
                assert relayed_video == ws_video_pkt

                # Reverse direction: UDP video peer -> WS binary 0x02
                peer_video_pkt = pack_hph1(MSG_VIDEO, "gw_room", "tcp_bob", 2, b"\x00\x00\x00\x02\x00\x00\x00\x01backjpg")
                udp_video_peer.sendto(peer_video_pkt, ("127.0.0.1", udp_srv.video.port))
                ws_bin_video = None
                for _ in range(5):
                    frame = await asyncio.wait_for(ws.recv(), timeout=2.0)
                    if isinstance(frame, bytes):
                        ws_bin_video = frame
                        break
                assert ws_bin_video == bytes([CHANNEL_VIDEO]) + peer_video_pkt

            # 5) WS closed cleanly -> upstream TCP connection MUST close promptly (no leaked session!)
            for _ in range(40):
                if "ws_alice" not in tcp_state.clients:
                    break
                await asyncio.sleep(0.05)
            assert "ws_alice" not in tcp_state.clients
            assert "ws_alice" not in server_auth._sessions

            # Same username can immediately log in again!
            async with websockets.connect(ws_url) as ws2:
                await ws2.send(json.dumps({"type": "login", "payload": {"username": "ws_alice", "password": "pw"}}))
                relogin_resp = json.loads(await asyncio.wait_for(ws2.recv(), timeout=2.0))
                assert relogin_resp["ok"] is True
                assert relogin_resp["type"] == "login_ok"
        finally:
            await tcp_peer.close()
            udp_voice_peer.close()
            udp_video_peer.close()
            gw_task.cancel()
            await asyncio.gather(gw_task, return_exceptions=True)
            udp_srv.stop()
            tcp_srv.close()
            await tcp_srv.wait_closed()

    asyncio.run(scenario())


def test_main_system_configures_all_four_ports():
    sys_obj = HPHMeetingSystem("0.0.0.0", 8888, 9999, 8765, udp_video_port=10000)
    assert sys_obj.server_host == "0.0.0.0"
    assert sys_obj.tcp_port == 8888
    assert sys_obj.udp_port == 9999
    assert sys_obj.udp_video_port == 10000
    assert sys_obj.gateway_port == 8765


def _pick_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _pick_free_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_main_hph_meeting_system_start_all_and_clean_shutdown():
    """Verify HPHMeetingSystem.start_all() with host='0.0.0.0' bridges WS->TCP and shuts down cleanly."""
    async def scenario():
        tcp_port = _pick_free_tcp_port()
        ws_port = _pick_free_tcp_port()
        udp_voice = _pick_free_udp_port()
        udp_video = _pick_free_udp_port()

        system = HPHMeetingSystem(
            host="0.0.0.0",
            tcp_port=tcp_port,
            udp_port=udp_voice,
            gateway_port=ws_port,
            udp_video_port=udp_video,
        )
        run_task = asyncio.create_task(system.start_all())
        try:
            # Allow TCP/UDP/WS tasks to bind sockets before connecting
            await asyncio.sleep(0.15)
            ws_url = f"ws://127.0.0.1:{ws_port}"
            connected = False
            for _ in range(20):
                try:
                    async with websockets.connect(ws_url, open_timeout=1.0) as ws:
                        await ws.send(json.dumps({"type": "login", "payload": {"username": "main_user", "password": "pw"}}))
                        resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                        assert resp["ok"] is True and resp["type"] == "login_ok"
                        connected = True
                        break
                except Exception:
                    await asyncio.sleep(0.05)
            assert connected, "Could not connect to HPHMeetingSystem gateway"
        finally:
            await system.shutdown()
            await asyncio.wait_for(run_task, timeout=3.0)
            assert system.running is False

    asyncio.run(scenario())


def test_gateway_blocks_unauthenticated_binary_udp_frames():
    """Unauthenticated WS clients must NOT have binary UDP frames relayed to UDP ports."""
    async def scenario():
        tcp_srv, tcp_port = await start_test_tcp_server(host="127.0.0.1", port=0)
        # Disable UDPServer auth here to prove the Gateway itself enforces auth on binary relay
        udp_srv = UDPServer(host="127.0.0.1", voice_port=0, video_port=0, require_auth=False)
        udp_srv.voice.start()
        udp_srv.video.start()

        gw = Gateway(
            tcp_host="127.0.0.1",
            tcp_port=tcp_port,
            web_port=0,
            host="127.0.0.1",
            udp_host="127.0.0.1",
            udp_voice_port=udp_srv.voice.port,
            udp_video_port=udp_srv.video.port,
        )
        gw_task = asyncio.create_task(gw.start())
        for _ in range(50):
            if gw._server is not None and gw.web_port != 0:
                break
            await asyncio.sleep(0.02)
        assert gw.web_port != 0

        udp_voice_peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp_voice_peer.bind(("127.0.0.1", 0))
        udp_voice_peer.settimeout(0.25)

        try:
            udp_voice_peer.sendto(
                pack_hph1(MSG_JOIN, "sec_room", "listener", 0, b""),
                ("127.0.0.1", udp_srv.voice.port),
            )
            await asyncio.sleep(0.05)

            ws_url = f"ws://127.0.0.1:{gw.web_port}"
            async with websockets.connect(ws_url) as ws:
                # Before login: send binary voice & video JOIN + media frames
                await ws.send(bytes([CHANNEL_VOICE]) + pack_hph1(MSG_JOIN, "sec_room", "intruder", 0, b""))
                await ws.send(bytes([CHANNEL_VOICE]) + pack_hph1(MSG_VOICE, "sec_room", "intruder", 1, b"spoof"))
                await ws.send(bytes([CHANNEL_VIDEO]) + pack_hph1(MSG_JOIN, "sec_room", "intruder", 0, b""))
                await ws.send(bytes([CHANNEL_VIDEO]) + pack_hph1(MSG_VIDEO, "sec_room", "intruder", 1, b"spoofv"))
                await asyncio.sleep(0.1)

                assert "intruder" not in udp_srv.voice.rooms.get("sec_room", type("R", (), {"users": {}})()).users.values()
                assert udp_srv.video.rooms == {}
                with pytest.raises(socket.timeout):
                    await asyncio.to_thread(udp_voice_peer.recvfrom, 65535)

                # After login_ok: binary UDP frames ARE relayed
                await ws.send(json.dumps({"type": "login", "payload": {"username": "authed_ws", "password": "pw"}}))
                login_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert login_resp["ok"] is True

                await ws.send(bytes([CHANNEL_VOICE]) + pack_hph1(MSG_JOIN, "sec_room", "authed_ws", 0, b""))
                await asyncio.sleep(0.05)
                voice_pkt = pack_hph1(MSG_VOICE, "sec_room", "authed_ws", 2, b"legit_audio")
                await ws.send(bytes([CHANNEL_VOICE]) + voice_pkt)
                udp_voice_peer.settimeout(1.5)
                got, _ = await asyncio.to_thread(udp_voice_peer.recvfrom, 65535)
                assert got == voice_pkt
        finally:
            udp_voice_peer.close()
            gw_task.cancel()
            await asyncio.gather(gw_task, return_exceptions=True)
            udp_srv.stop()
            tcp_srv.close()
            await tcp_srv.wait_closed()

    asyncio.run(scenario())


def test_gateway_wss_to_tls_tcp_end_to_end(tmp_path):
    """End-to-end WSS (wss://) -> TLS TCP server login and bidirectional chat."""
    cert_path, key_path = generate_self_signed_cert(
        tmp_path / "gw.crt",
        tmp_path / "gw.key",
    )
    srv_ctx = create_server_ssl_context(str(cert_path), str(key_path))
    cli_ctx = create_client_ssl_context(cafile=str(cert_path))

    async def scenario():
        tcp_srv, tcp_port = await start_test_tcp_server(host="127.0.0.1", port=0, ssl_context=srv_ctx)
        gw = Gateway(
            tcp_host="127.0.0.1",
            tcp_port=tcp_port,
            web_port=0,
            host="127.0.0.1",
            ssl_context=srv_ctx,
            tcp_ssl_context=cli_ctx,
        )
        gw_task = asyncio.create_task(gw.start())
        for _ in range(50):
            if gw._server is not None and gw.web_port != 0:
                break
            await asyncio.sleep(0.02)
        assert gw.web_port != 0

        tcp_peer = await AsyncTCPTestClient.connect("127.0.0.1", tcp_port, ssl_context=cli_ctx)
        try:
            assert (await tcp_peer.login("tls_tcp_bob", "pw"))["ok"] is True

            wss_url = f"wss://127.0.0.1:{gw.web_port}"
            async with websockets.connect(wss_url, ssl=cli_ctx) as ws:
                await ws.send(json.dumps({"type": "login", "payload": {"username": "wss_alice", "password": "pw"}}))
                login_resp = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                assert login_resp["ok"] is True and login_resp["type"] == "login_ok"

                await ws.send(json.dumps({"type": "join_room", "payload": {"room": "tls_room"}}))
                join_ok = None
                for _ in range(5):
                    m = json.loads(await asyncio.wait_for(ws.recv(), timeout=2.0))
                    if m.get("type") == "join_room_ok":
                        join_ok = m
                        break
                assert join_ok is not None

                await tcp_peer.send({"type": "join_room", "payload": {"room": "tls_room"}})
                await tcp_peer.recv_until(lambda m: m.get("type") == "join_room_ok")

                await ws.send(json.dumps({"type": "chat", "payload": {"text": "hello wss"}}))
                got_tcp = await tcp_peer.recv_until(lambda m: m.get("type") == "chat")
                assert got_tcp["from"] == "wss_alice"
                assert got_tcp["payload"]["text"] == "hello wss"

                await tcp_peer.send({"type": "chat", "payload": {"text": "hello tls tcp"}})
                got_ws = None
                for _ in range(5):
                    raw = await asyncio.wait_for(ws.recv(), timeout=2.0)
                    m = json.loads(raw)
                    if m.get("type") == "chat":
                        got_ws = m
                        break
                assert got_ws is not None
                assert got_ws["from"] == "tls_tcp_bob"
                assert got_ws["payload"]["text"] == "hello tls tcp"
        finally:
            await tcp_peer.close()
            gw_task.cancel()
            await asyncio.gather(gw_task, return_exceptions=True)
            tcp_srv.close()
            await tcp_srv.wait_closed()

    asyncio.run(scenario())


def test_main_hph_meeting_system_tls_fails_fast_without_cert_key(tmp_path):
    """HPHMeetingSystem must fail fast when TLS is enabled without valid cert/key."""
    with pytest.raises(ValueError):
        HPHMeetingSystem(
            "127.0.0.1",
            8888,
            9999,
            8765,
            tls_enabled=True,
            tls_cert="",
            tls_key="",
        )

    with pytest.raises(FileNotFoundError):
        HPHMeetingSystem(
            "127.0.0.1",
            8888,
            9999,
            8765,
            tls_enabled=True,
            tls_cert=str(tmp_path / "missing.crt"),
            tls_key=str(tmp_path / "missing.key"),
        )

    cert_path, key_path = generate_self_signed_cert(
        tmp_path / "sys.crt",
        tmp_path / "sys.key",
    )
    sys_tls = HPHMeetingSystem(
        "127.0.0.1",
        8888,
        9999,
        8765,
        tls_enabled=True,
        tls_cert=str(cert_path),
        tls_key=str(key_path),
        udp_require_auth=True,
    )
    assert sys_tls.ssl_context is not None
    assert sys_tls.tcp_client_ssl_context is not None
    assert sys_tls.udp_require_auth is True

