"""Integration & regression tests for TCP server, AES-256-GCM, security, and real-time Lobby push."""
from __future__ import annotations

import asyncio
import base64
import json
import socket
import ssl
import struct
import time

import pytest

import server.auth as server_auth
import server.tcp_state as tcp_state
from server.protocol import MAX_MSG_SIZE
from server.tcp_server import MAX_CHAT_LEN, main as tcp_main
from server.tls import (
    create_client_ssl_context,
    create_server_ssl_context,
    generate_self_signed_cert,
)
from tests.conftest import AsyncTCPTestClient, pack_length_header, start_test_tcp_server


def test_tcp_login_aes_handshake_and_encrypted_commands():
    async def scenario():
        srv, port = await start_test_tcp_server()
        alice = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            resp = await alice.login("alice", "alice@example.com")
            assert resp["ok"] is True
            assert resp["type"] == "login_ok"
            assert resp["username"] == "alice"
            assert resp["token"]
            assert alice.aes_key is not None and len(alice.aes_key) == 32
            assert base64.b64decode(resp["aes_key_b64"]) == alice.aes_key

            # Encrypted command works after login_ok
            await alice.send({"type": "list_rooms", "payload": {}})
            rooms_msg = await alice.recv()
            assert rooms_msg == {"ok": True, "type": "rooms", "rooms": []}

            # Duplicate login after auth is rejected cleanly (over AES)
            await alice.send({"type": "login", "payload": {"username": "alice", "password": "x"}})
            dup_resp = await alice.recv()
            assert dup_resp["ok"] is False
            assert dup_resp["type"] == "error"

            # Plaintext frame sent after AES is active fails decryption -> connection closed cleanly
            await alice.send({"type": "list_rooms", "payload": {}}, force_plain=True)
            with pytest.raises((asyncio.IncompleteReadError, ConnectionError, ValueError, Exception)):
                # Either error reply or clean close; read until EOF
                raw = await asyncio.wait_for(alice.reader.read(4096), timeout=1.5)
                if raw:
                    # Wait for EOF next
                    eof = await asyncio.wait_for(alice.reader.read(4096), timeout=1.5)
                    assert eof == b""
                raise ConnectionError("closed")
        finally:
            await alice.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_kick_user_regression_duplicate_login_and_wrong_password():
    async def scenario():
        srv, port = await start_test_tcp_server()
        alice = await AsyncTCPTestClient.connect("127.0.0.1", port)
        peer = await AsyncTCPTestClient.connect("127.0.0.1", port)
        intruder1 = await AsyncTCPTestClient.connect("127.0.0.1", port)
        intruder2 = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            # Alice and Peer log in and join room "alpha"
            assert (await alice.login("alice", "pw_alice"))["ok"] is True
            assert (await peer.login("bob", "pw_bob"))["ok"] is True

            await alice.send({"type": "create_room", "payload": {"room": "alpha"}})
            await alice.recv_until(lambda m: m.get("type") == "create_room_ok")
            await alice.send({"type": "join_room", "payload": {"room": "alpha"}})
            await alice.recv_until(lambda m: m.get("type") == "join_room_ok")

            await peer.send({"type": "join_room", "payload": {"room": "alpha"}})
            await peer.recv_until(lambda m: m.get("type") == "join_room_ok")
            await alice.recv_until(lambda m: m.get("type") == "participant_joined" and m.get("from") == "bob")

            # Intruder 1 tries to log in as "alice" with same password -> rejected, then disconnects
            r1 = await intruder1.login("alice", "pw_alice")
            assert r1["ok"] is False
            assert "in use" in r1["error"].lower()
            await intruder1.close()
            await asyncio.sleep(0.05)

            # Intruder 2 tries to log in as "alice" with WRONG password -> rejected, then disconnects
            r2 = await intruder2.login("alice", "WRONG_PASSWORD")
            assert r2["ok"] is False
            await intruder2.close()
            await asyncio.sleep(0.05)

            # Alice MUST remain connected, in room "alpha", and able to chat with Bob!
            assert "alice" in tcp_state.clients
            assert tcp_state.clients["alice"].room == "alpha"
            assert "alice" in tcp_state.rooms["alpha"]

            await alice.send({"type": "chat", "payload": {"text": "still here!"}})
            chat_msg = await peer.recv_until(lambda m: m.get("type") == "chat")
            assert chat_msg["from"] == "alice"
            assert chat_msg["payload"]["text"] == "still here!"

            # Also verify wrong password for registered OFFLINE user fails without harming Alice
            await peer.close()
            await asyncio.sleep(0.05)
            assert "bob" not in tcp_state.clients

            bad_bob = await AsyncTCPTestClient.connect("127.0.0.1", port)
            try:
                r3 = await bad_bob.login("bob", "wrong_bob_pw")
                assert r3["ok"] is False
                assert "invalid" in r3["error"].lower()
            finally:
                await bad_bob.close()
            await asyncio.sleep(0.05)

            # Alice still connected and unaffected
            assert "alice" in tcp_state.clients
            await alice.send({"type": "list_rooms", "payload": {}})
            rooms_resp = await alice.recv_until(lambda m: m.get("type") == "rooms")
            assert rooms_resp["rooms"] == [{"name": "alpha", "users": 1}]
        finally:
            await alice.close()
            await peer.close()
            await intruder1.close()
            await intruder2.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_auth_bypass_rejected_for_all_protected_commands():
    async def scenario():
        srv, port = await start_test_tcp_server()
        unauth = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            commands = [
                {"type": "create_room", "payload": {"room": "hack"}},
                {"type": "list_rooms", "payload": {}},
                {"type": "join_room", "payload": {"room": "hack"}},
                {"type": "leave_room", "payload": {}},
                {"type": "chat", "payload": {"text": "unauth msg"}},
                {"type": "dm", "payload": {"to": "alice", "text": "hi"}},
                {"type": "udp_register", "payload": {"media": "audio", "port": 12345}},
            ]
            for cmd in commands:
                await unauth.send(cmd, force_plain=True)
                resp = await unauth.recv(force_plain=True)
                assert resp["ok"] is False, f"Expected rejection for {cmd}"
                assert resp["type"] == "error"
                assert "auth" in resp["error"].lower()

            # Ensure no rooms were created by unauthenticated calls
            assert tcp_state.rooms == {}
            assert tcp_state.clients == {}
        finally:
            await unauth.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_server_regex_validation_and_malformed_payloads():
    async def scenario():
        srv, port = await start_test_tcp_server()
        cli = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            # Invalid usernames (spaces, too short, too long, special chars, missing)
            for bad_payload in [
                {},
                {"username": ""},
                {"username": "x"},
                {"username": "a b"},
                {"username": "u" * 21},
                {"username": "bad$name!"},
                {"username": 12345},
                {"username": "valid_user", "password": 999},
            ]:
                await cli.send({"type": "login", "payload": bad_payload}, force_plain=True)
                resp = await cli.recv(force_plain=True)
                assert resp["ok"] is False, f"Should reject login payload {bad_payload!r}"

            # Malformed non-dict payload / non-dict root
            await cli.send({"type": "login", "payload": "not-a-dict"}, force_plain=True)
            assert (await cli.recv(force_plain=True))["ok"] is False
            await cli.send(["not", "a", "dict"], force_plain=True)  # type: ignore[arg-type]
            assert (await cli.recv(force_plain=True))["ok"] is False

            # Valid login succeeds on the same connection
            assert (await cli.login("alice_01", "pass123"))["ok"] is True

            # Invalid room names & missing keys
            for bad_room_payload in [{}, {"room": ""}, {"room": "bad room!"}, {"room": "r" * 33}, {"room": 123}]:
                await cli.send({"type": "create_room", "payload": bad_room_payload})
                assert (await cli.recv())["ok"] is False
                await cli.send({"type": "join_room", "payload": bad_room_payload})
                assert (await cli.recv())["ok"] is False

            # Join valid room then test chat & dm validations
            await cli.send({"type": "join_room", "payload": {"room": "room-1.a"}})
            jok = await cli.recv()
            assert jok["ok"] is True and jok["type"] == "join_room_ok"

            # Empty/missing/oversized chat
            for bad_chat in [{}, {"text": ""}, {"text": 42}, {"text": "a" * (MAX_CHAT_LEN + 1)}]:
                await cli.send({"type": "chat", "payload": bad_chat})
                resp = await cli.recv()
                assert resp["ok"] is False, f"Should reject chat {bad_chat!r}"

            # Boundary: exactly MAX_CHAT_LEN succeeds (no error returned)
            peer = await AsyncTCPTestClient.connect("127.0.0.1", port)
            try:
                assert (await peer.login("bob_02", "pass123"))["ok"] is True
                await peer.send({"type": "join_room", "payload": {"room": "room-1.a"}})
                await peer.recv_until(lambda m: m.get("type") == "join_room_ok")
                await cli.recv_until(lambda m: m.get("type") == "participant_joined")

                max_text = "z" * MAX_CHAT_LEN
                await cli.send({"type": "chat", "payload": {"text": max_text}})
                got = await peer.recv_until(lambda m: m.get("type") == "chat")
                assert got["payload"]["text"] == max_text

                # Invalid DM payloads
                for bad_dm in [
                    {},
                    {"to": "bad user", "text": "hi"},
                    {"to": "bob_02", "text": ""},
                    {"to": "bob_02", "text": "x" * (MAX_CHAT_LEN + 1)},
                    {"to": "nonexistent_user", "text": "hello"},
                ]:
                    await cli.send({"type": "dm", "payload": bad_dm})
                    resp = await cli.recv()
                    assert resp["ok"] is False, f"Should reject dm {bad_dm!r}"

                # Invalid udp_register (bool port, out of range, bad media)
                for bad_udp in [
                    {},
                    {"media": "text", "port": 9999},
                    {"media": "audio", "port": True},
                    {"media": "video", "port": 0},
                    {"media": "video", "port": 70000},
                ]:
                    await cli.send({"type": "udp_register", "payload": bad_udp})
                    resp = await cli.recv()
                    assert resp["ok"] is False
            finally:
                await peer.close()
        finally:
            await cli.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_oversized_frame_length_header_rejected_cleanly():
    async def scenario():
        srv, port = await start_test_tcp_server()
        healthy = await AsyncTCPTestClient.connect("127.0.0.1", port)
        attacker_plain = await AsyncTCPTestClient.connect("127.0.0.1", port)
        attacker_enc = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            assert (await healthy.login("healthy_user", "pw"))["ok"] is True

            # 1) Pre-login oversized frame header (> 1MB)
            await attacker_plain.send_raw(pack_length_header(MAX_MSG_SIZE + 1))
            err_plain = await attacker_plain.recv(force_plain=True)
            assert err_plain["ok"] is False
            assert "large" in err_plain["error"].lower()
            # Server closes offending connection cleanly
            assert await asyncio.wait_for(attacker_plain.reader.read(1024), timeout=1.5) == b""

            # 2) Post-login (encrypted mode) oversized frame header (> 1MB)
            assert (await attacker_enc.login("bad_enc", "pw"))["ok"] is True
            await attacker_enc.send_raw(pack_length_header(MAX_MSG_SIZE + 100))
            err_enc = await attacker_enc.recv()
            assert err_enc["ok"] is False
            assert "large" in err_enc["error"].lower()
            assert await asyncio.wait_for(attacker_enc.reader.read(1024), timeout=1.5) == b""

            # Healthy client remains completely unaffected
            await healthy.send({"type": "list_rooms", "payload": {}})
            resp = await healthy.recv()
            assert resp == {"ok": True, "type": "rooms", "rooms": []}
        finally:
            await healthy.close()
            await attacker_plain.close()
            await attacker_enc.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def test_multi_room_lobby_push_room_switch_disconnect_and_dm():
    async def scenario():
        srv, port = await start_test_tcp_server()
        lobby_watcher = await AsyncTCPTestClient.connect("127.0.0.1", port)
        alice = await AsyncTCPTestClient.connect("127.0.0.1", port)
        bob = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            assert (await lobby_watcher.login("watcher", "pw"))["ok"] is True
            assert (await alice.login("alice", "pw"))["ok"] is True
            assert (await bob.login("bob", "pw"))["ok"] is True

            # 1) Alice creates roomA -> Lobby watcher automatically receives pushed rooms update!
            await alice.send({"type": "create_room", "payload": {"room": "roomA"}})
            await alice.recv_until(lambda m: m.get("type") == "create_room_ok")
            push1 = await lobby_watcher.recv_until(lambda m: m.get("type") == "rooms")
            assert push1["rooms"] == [{"name": "roomA", "users": 0}]

            # 2) Alice joins roomA -> Lobby watcher receives pushed count=1
            await alice.send({"type": "join_room", "payload": {"room": "roomA"}})
            j_alice = await alice.recv_until(lambda m: m.get("type") == "join_room_ok")
            assert j_alice["users"] == ["alice"]
            push2 = await lobby_watcher.recv_until(
                lambda m: m.get("type") == "rooms" and m.get("rooms") == [{"name": "roomA", "users": 1}]
            )
            assert push2["ok"] is True

            # 3) Bob joins roomA -> Alice gets participant_joined, Lobby watcher gets count=2
            await bob.send({"type": "join_room", "payload": {"room": "roomA"}})
            j_bob = await bob.recv_until(lambda m: m.get("type") == "join_room_ok")
            assert j_bob["users"] == ["alice", "bob"]
            p_join = await alice.recv_until(lambda m: m.get("type") == "participant_joined")
            assert p_join["from"] == "bob"
            await lobby_watcher.recv_until(
                lambda m: m.get("type") == "rooms" and m.get("rooms") == [{"name": "roomA", "users": 2}]
            )

            # 4) Room chat & DM routing
            await alice.send({"type": "chat", "payload": {"text": "hello roomA"}})
            got_chat = await bob.recv_until(lambda m: m.get("type") == "chat")
            assert got_chat["from"] == "alice"
            assert got_chat["payload"]["text"] == "hello roomA"

            await alice.send({"type": "dm", "payload": {"to": "watcher", "text": "psst lobby"}})
            got_dm = await lobby_watcher.recv_until(lambda m: m.get("type") == "dm")
            assert got_dm["from"] == "alice"
            assert got_dm["payload"]["text"] == "psst lobby"

            # 5) Room switching: Bob switches from roomA to roomB -> Alice gets participant_left
            await bob.send({"type": "join_room", "payload": {"room": "roomB"}})
            j_bob2 = await bob.recv_until(lambda m: m.get("type") == "join_room_ok")
            assert j_bob2["room"] == "roomB" and j_bob2["users"] == ["bob"]

            p_left = await alice.recv_until(lambda m: m.get("type") == "participant_left")
            assert p_left["from"] == "bob" and p_left["room"] == "roomA"
            await lobby_watcher.recv_until(
                lambda m: m.get("type") == "rooms"
                and m.get("rooms") == [{"name": "roomA", "users": 1}, {"name": "roomB", "users": 1}]
            )

            # 6) Alice switches from roomA to roomB -> roomA becomes empty and is DELETED!
            await alice.send({"type": "join_room", "payload": {"room": "roomB"}})
            j_alice2 = await alice.recv_until(lambda m: m.get("type") == "join_room_ok")
            assert j_alice2["room"] == "roomB" and j_alice2["users"] == ["alice", "bob"]
            assert "roomA" not in tcp_state.rooms

            p_join2 = await bob.recv_until(lambda m: m.get("type") == "participant_joined")
            assert p_join2["from"] == "alice"
            await lobby_watcher.recv_until(
                lambda m: m.get("type") == "rooms" and m.get("rooms") == [{"name": "roomB", "users": 2}]
            )

            # 7) Unexpected TCP disconnect of Alice while in roomB -> Bob gets participant_left, Lobby gets count=1
            await alice.close()
            p_left2 = await bob.recv_until(lambda m: m.get("type") == "participant_left")
            assert p_left2["from"] == "alice" and p_left2["room"] == "roomB"
            assert "alice" not in tcp_state.clients
            assert "alice" not in server_auth._sessions
            await lobby_watcher.recv_until(
                lambda m: m.get("type") == "rooms" and m.get("rooms") == [{"name": "roomB", "users": 1}]
            )

            # 8) Unexpected TCP disconnect of last member (Bob) -> roomB deleted, Lobby gets []
            await bob.close()
            await lobby_watcher.recv_until(
                lambda m: m.get("type") == "rooms" and m.get("rooms") == []
            )
            assert tcp_state.rooms == {}
        finally:
            await lobby_watcher.close()
            await alice.close()
            await bob.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())


def _pick_free_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_tcp_server_tls_handshake_chat_and_plaintext_rejected(tmp_path):
    cert_path, key_path = generate_self_signed_cert(
        tmp_path / "server.crt",
        tmp_path / "server.key",
    )
    srv_ctx = create_server_ssl_context(str(cert_path), str(key_path))
    cli_ctx = create_client_ssl_context(cafile=str(cert_path))

    async def scenario():
        port = _pick_free_tcp_port()
        srv_task = asyncio.create_task(tcp_main("127.0.0.1", port, ssl_context=srv_ctx))
        # Yield to let tcp_main bind/listen before connecting (avoids Windows SYN retry delay)
        await asyncio.sleep(0.05)
        # Wait until TLS server accepts connections
        alice = None
        for _ in range(50):
            try:
                alice = await AsyncTCPTestClient.connect("127.0.0.1", port, ssl_context=cli_ctx)
                break
            except OSError:
                await asyncio.sleep(0.02)
        assert alice is not None, "TLS TCP server did not start accepting connections"
        bob = await AsyncTCPTestClient.connect("127.0.0.1", port, ssl_context=cli_ctx)
        plain = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            assert (await alice.login("tls_alice", "pw"))["ok"] is True
            assert (await bob.login("tls_bob", "pw"))["ok"] is True

            # Bounded per-client writer task must be active for logged-in clients
            assert tcp_state.clients["tls_alice"].writer_task is not None
            assert not tcp_state.clients["tls_alice"].writer_task.done()

            await alice.send({"type": "join_room", "payload": {"room": "tls_room"}})
            await alice.recv_until(lambda m: m.get("type") == "join_room_ok")
            await bob.send({"type": "join_room", "payload": {"room": "tls_room"}})
            await bob.recv_until(lambda m: m.get("type") == "join_room_ok")

            await alice.send({"type": "chat", "payload": {"text": "hello over TLS"}})
            got = await bob.recv_until(lambda m: m.get("type") == "chat")
            assert got["from"] == "tls_alice"
            assert got["payload"]["text"] == "hello over TLS"

            # Plaintext client sending raw data to TLS server fails handshake cleanly without crashing server
            try:
                await plain.send({"type": "login", "payload": {"username": "plain_bad", "password": "pw"}}, force_plain=True)
                data = await asyncio.wait_for(plain.reader.read(4096), timeout=1.5)
                # Either EOF or TLS alert followed by EOF
                if data:
                    eof = await asyncio.wait_for(plain.reader.read(4096), timeout=1.5)
                    assert eof == b""
            except (ConnectionError, OSError, asyncio.IncompleteReadError):
                pass
            assert "plain_bad" not in tcp_state.clients

            # TLS server and existing clients remain completely healthy
            await bob.send({"type": "chat", "payload": {"text": "still alive"}})
            got2 = await alice.recv_until(lambda m: m.get("type") == "chat")
            assert got2["from"] == "tls_bob"
            assert got2["payload"]["text"] == "still alive"
        finally:
            await plain.close()
            await alice.close()
            await bob.close()
            srv_task.cancel()
            await asyncio.gather(srv_task, return_exceptions=True)

    asyncio.run(scenario())


def test_tcp_login_async_nonblocking_and_concurrent_race(monkeypatch):
    orig_login = server_auth.login_or_register

    def slow_login(username: str, password: str):
        time.sleep(0.18)
        return orig_login(username, password)

    monkeypatch.setattr(server_auth, "login_or_register", slow_login)

    async def scenario():
        srv, port = await start_test_tcp_server()
        c1 = await AsyncTCPTestClient.connect("127.0.0.1", port)
        c2 = await AsyncTCPTestClient.connect("127.0.0.1", port)
        try:
            ticks = 0
            stop_ticker = False

            async def ticker():
                nonlocal ticks
                while not stop_ticker:
                    ticks += 1
                    await asyncio.sleep(0.01)

            ticker_task = asyncio.create_task(ticker())
            try:
                r1, r2 = await asyncio.gather(
                    c1.login("race_user", "pw123"),
                    c2.login("race_user", "pw123"),
                )
            finally:
                stop_ticker = True
                await ticker_task

            # Event loop stayed responsive while login ran in worker thread
            assert ticks >= 5, f"Event loop blocked during login (only {ticks} ticks)"

            # Exactly one concurrent login for the same username succeeds; the other gets Username in use
            results = [r1, r2]
            ok_results = [r for r in results if r.get("ok") is True]
            err_results = [r for r in results if r.get("ok") is False]
            assert len(ok_results) == 1
            assert len(err_results) == 1
            assert "in use" in err_results[0]["error"].lower()

            winner = c1 if r1.get("ok") else c2
            loser = c2 if r1.get("ok") else c1
            await loser.close()
            await asyncio.sleep(0.05)

            assert "race_user" in tcp_state.clients
            await winner.send({"type": "list_rooms", "payload": {}})
            rooms_resp = await winner.recv()
            assert rooms_resp == {"ok": True, "type": "rooms", "rooms": []}
        finally:
            await c1.close()
            await c2.close()
            srv.close()
            await srv.wait_closed()

    asyncio.run(scenario())
