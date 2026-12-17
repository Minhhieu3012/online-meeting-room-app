# 🧑🏻‍💻 HPH Meeting - Online Meeting Application

[![Release](https://github.com/Minhhieu3012/online-meeting-room-app/actions/workflows/release.yml/badge.svg)](https://github.com/Minhhieu3012/online-meeting-room-app/actions/workflows/release.yml)
[![Latest Release](https://img.shields.io/github/v/release/Minhhieu3012/online-meeting-room-app)](https://github.com/Minhhieu3012/online-meeting-room-app/releases/latest)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)

## Introduction
HPH Meeting is a real-time online meeting application supporting multi-room text chat, direct messages, voice chat, video calling, and a WebSocket gateway.
Built on a Client–Server architecture over TCP (with optional TLS 1.2+) and UDP with a modular Tkinter GUI, the project focuses on security, low latency, and clean extensibility.

---

## Objectives
- Provide a high-performance, low-latency real-time communication platform.
- Protect control, chat, and media traffic with TLS 1.2+, per-session & per-room AES-256-GCM encryption, UDP session token authentication, and server-side validation.
- Deliver a responsive, thread-safe Tkinter GUI with graceful degradation when optional audio/video libraries or hardware are absent.

---

## Key Features

### Text Chat & Control (TCP — Port `8888`)
- Length-prefixed (`!I`, max 1 MB) JSON protocol over TCP (optionally wrapped in **TLS 1.2+**).
- `login` handshake followed by per-session **AES-256-GCM** encrypted frames for all subsequent messages after `login_ok`.
- Room-based group chat (`chat`) and direct messaging (`dm`).
- Bounded per-client outbound queues (`HPH_CLIENT_QUEUE_SIZE`, `HPH_SEND_TIMEOUT`) and concurrent `asyncio.gather` broadcasts prevent slow clients from stalling other peers.

### Voice Chat (UDP — Port `9999`)
- Low-latency audio relay using the `HPH1` UDP binary protocol (`MSG_VOICE`, `MSG_JOIN`, `MSG_LEAVE`, `MSG_KEEPALIVE`).
- End-to-end per-room **AES-256-GCM + AAD** encryption (room key issued via `join_room_ok` as `media_key_b64`, binding the `HPH1` header bytes as AAD while keeping the UDP server a zero-crypto relay).
- Captures and plays 16 kHz, mono, 16-bit PCM audio via PyAudio (20 ms frames).
- Receive-only mode when joining a room with mic off — muting keeps speaker playback active without flooding silence packets.

### Video Call (UDP — Port `10000`)
- Captures webcam frames → compresses to JPEG → encrypts per-fragment payloads end-to-end with per-room **AES-256-GCM + AAD** while preserving **MTU ≤ 1200 bytes** (`HPH1` header + encrypted `!IHH` fragment header & chunk) → relays by active room.
- Receiver authenticates/decrypts and reassembles fragments in order using frame IDs and sequence numbers (`seq`), dropping tampered, incomplete, or stale frames cleanly.
- Supports receive-only mode (even without a webcam) and live camera on/off control (releasing the webcam device when turned off).
- Thread-safe Tkinter rendering via background-thread decode/buffer + main-thread Canvas render loop with Picture-in-Picture local preview.

### Multi-Room & Real-Time Lobby
- Create, join, switch, and leave rooms dynamically; empty rooms and their media keys are cleaned up automatically.
- **Real-time Lobby push**: Server proactively pushes updated `rooms` statistics to all authenticated clients in the Lobby whenever rooms or participant counts change, backed by a 5-second client fallback refresh.

### Security & Stability
- **TLS 1.2+ Transport Security**: Optional TLS on TCP (`8888`) and `wss://` on WebSocket Gateway (`8765`) via `--tls-enabled`, `--tls-cert`, `--tls-key` (or `HPH_TLS_*` env vars), with verified CA or dev-only insecure mode on the client (`HPH_TLS_ENABLED`, `HPH_TLS_CAFILE`, `HPH_TLS_INSECURE`).
- **Non-blocking Authentication**: Username + email login (auto-register on first login; PBKDF2-HMAC-SHA256 hashing) runs off the event loop via `asyncio.to_thread` for both PBKDF2 and disk I/O; no auto-seeded default test user.
- **UDP Session Token Auth & Anti-Spoofing**: Enabled by default (`--udp-require-auth`, `HPH_UDP_REQUIRE_AUTH=1`; disable with `--no-udp-require-auth`). `MSG_JOIN`, `MSG_KEEPALIVE`, and `MSG_LEAVE` require a valid TCP-issued session token, with source-address binding against spoofing and instant revocation on logout/disconnect.
- **End-to-End Media & Control Crypto**: Per-session **AES-256-GCM** on TCP after `login_ok` and per-room **AES-256-GCM + AAD** on UDP voice & video media payloads; unauthenticated commands are rejected.
- **Input Validation & Rate Limiting**: Regex validation on client and server (`username`, `room`, chat length limit, 1 MB max frame length), plus non-blocking per-source **UDP token-bucket rate limiting** on both voice and video ports.

### WebSocket Gateway (Port `8765`)
- Bridges WebSocket (`ws://` or `wss://` when TLS is enabled) clients to both TCP and UDP servers:
  - **Text frames**: JSON messages bridged to TCP (plaintext before `login_ok`, AES-256-GCM after `login_ok`; uses TLS to TCP when server TLS is enabled).
  - **Binary frames**: 1-byte channel prefix + raw `HPH1` packet (dropped until the session completes `login_ok`):
    - `0x01` ⇄ UDP Voice (`9999`)
    - `0x02` ⇄ UDP Video (`10000`)

---

## Network Ports

| Service | Protocol | Default Port | Description |
| :--- | :--- | :--- | :--- |
| TCP Control & Chat | TCP / TLS | `8888` | Login, rooms, participant events, chat, DM (AES-256-GCM after `login_ok`) |
| UDP Voice Relay | UDP | `9999` | `HPH1` AES-256-GCM+AAD voice relay, token auth & per-source rate limiting |
| UDP Video Relay | UDP | `10000` | `HPH1` MTU-1200B AES-256-GCM+AAD video relay, token auth & per-source rate limiting |
| WebSocket Gateway | WS / WSS | `8765` | Text JSON ⇄ TCP and binary `0x01`/`0x02` ⇄ UDP Voice/Video relay |

---

## Architecture

```mermaid
flowchart LR
    tk["Desktop Tkinter Client"]
    ws["WebSocket Client"]
    gw["WebSocket Gateway (8765: ws/wss)"]
    tcp["TCP Control Server (8888: TLS 1.2+, AES-256-GCM, bounded queues)"]
    state["Async Auth and Room State (asyncio.to_thread PBKDF2, per-room media keys)"]
    voice["UDP Voice Relay (9999: HPH1, token auth, rate limiter)"]
    video["UDP Video Relay (10000: HPH1, token auth, rate limiter)"]

    tk -->|"TCP / TLS + AES-256-GCM"| tcp
    tk -->|"E2E AES-256-GCM+AAD"| voice
    tk -->|"E2E AES-256-GCM+AAD (MTU 1200B)"| video
    ws -->|"Text JSON, Binary 0x01/0x02"| gw
    gw -->|"TCP / TLS"| tcp
    gw -->|"0x01 UDP"| voice
    gw -->|"0x02 UDP"| video
    tcp -->|"Auth, rooms, media keys"| state
    state -.->|"Session tokens"| voice
    state -.->|"Session tokens"| video
```

- `main.py`: Unified launcher running TCP server, UDP Voice/Video servers, and WebSocket Gateway together (or individually via `--component`).
- `server/`: Server config (`config.py`), TLS 1.2+ context & self-signed cert helper (`tls.py`), TCP server (`tcp_server.py`), UDP relay + token auth + rate limiter (`udp_server.py`), protocol framing (`protocol.py`), async thread-safe auth (`auth.py`), room state & bounded broadcast routing (`tcp_state.py`, `rooms.py`, `routing.py`), crypto utilities (`utils.py`).
- `gateway/`: WebSocket (`ws://` / `wss://`) ⇄ TCP/UDP gateway (`ws_gateway.py`).
- `media/`: Real-time encrypted UDP voice client with AGC/limiter (`voice_chat.py`) and MTU-1200B encrypted video client with shared local webcam support (`video_call.py`).
- `client/`: Modular Tkinter GUI (`__main__.py`, `app.py`, `config.py`, `theme.py`, `gui_login.py`, `gui_lobby.py`, `gui_room.py`, `assets/`).

---

## Requirements
- Python 3.9+ (recommended: Python 3.12+, matching CI)
- Dependencies (see `requirements.txt`):
  - `cryptography>=42.0` (required for AES-256-GCM & X.509/TLS cert generation)
  - `websockets>=12.0` (required for WebSocket Gateway)
  - `numpy>=1.24` (optional: video frame decoding & voice volume scaling)
  - `pillow>=10.0` (optional: smooth logo & video canvas rendering)
  - `opencv-python>=4.9.0` (optional: webcam capture & JPEG encoding/decoding)
  - `pyaudio>=0.2.13` (optional: microphone & speaker audio I/O)

> **Note:** The GUI client starts and supports full text chat even if optional audio/video libraries (`pyaudio`, `opencv-python`, `pillow`) are not installed.

---

## Installation

### 1. Install all dependencies
```sh
pip install -r requirements.txt
```

### 2. Minimal / component-specific installs (optional)
- **Gateway only**:
  ```sh
  pip install -r gateway/requirements.txt
  ```
- **Client only**:
  ```sh
  pip install -r client/requirements.txt
  ```
- **Note on PyAudio (Windows/Linux)**: Installing `pyaudio` may require PortAudio / C build tools depending on your Python version and platform.

---

## Quick Start

### 1. Start the Server (TCP + UDP Voice/Video + WebSocket Gateway)
```sh
python main.py
```
Optional CLI flags:
```sh
python main.py --component all --host 0.0.0.0 --tcp-port 8888 --udp-port 9999 --udp-video-port 10000 --gateway-port 8765 --udp-require-auth
```
- `--component`: `all`, `servers`, `tcp`, `udp`, `gateway` (default: `all`).
- `--udp-require-auth` / `--no-udp-require-auth`: enforce or disable UDP session token auth (default: enabled via `HPH_UDP_REQUIRE_AUTH=1`).
- `--tls-enabled` / `--no-tls`, `--tls-cert <path>`, `--tls-key <path>`: enable TLS 1.2+ on TCP and `wss://` on Gateway.

#### Enabling TLS with a Self-Signed Certificate (Dev / LAN)
Generate a 365-day certificate + key (add your server's LAN IP to `san_ips` if needed):
```sh
python -c "from server.tls import generate_self_signed_cert; generate_self_signed_cert('certs/server.crt', 'certs/server.key', common_name='localhost', san_dns=('localhost',), san_ips=('127.0.0.1',))"
```
Start the server with TLS enabled:
```sh
python main.py --tls-enabled --tls-cert certs/server.crt --tls-key certs/server.key
```
Launch the GUI client trusting that certificate:
```sh
HPH_TLS_ENABLED=1 HPH_TLS_CAFILE=certs/server.crt python -m client
```
(On PowerShell: `$env:HPH_TLS_ENABLED="1"; $env:HPH_TLS_CAFILE="certs/server.crt"; python -m client`. For local testing without pinning a CA file, set `HPH_TLS_INSECURE=1`.)

> **Security:** `certs/` and key/certificate files (`*.key`, `*.pem`, `*.crt`) are gitignored — never commit private keys or local certificates to version control.

### 2. Launch the GUI Client
```sh
python -m client
```
- **Local testing**: The Login screen's **Server IP / Host** field defaults to `127.0.0.1` (configurable via `HPH_SERVER_HOST` or `client/config.py`).
- **LAN / VPN testing**: Enter the server machine's LAN or VPN IP address directly in the **Server IP / Host** field on the Login screen before signing in.

---

## Environment Variables

### Server (`server/config.py`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HPH_SERVER_HOST` | `0.0.0.0` | Bind address for TCP, UDP, and WebSocket Gateway |
| `HPH_TCP_PORT` | `8888` | TCP control & chat port |
| `HPH_UDP_PORT_VOICE` | `9999` | UDP voice relay port |
| `HPH_UDP_PORT_VIDEO` | `10000` | UDP video relay port |
| `HPH_GATEWAY_PORT` | `8765` | WebSocket Gateway (`ws://` / `wss://`) port |
| `HPH_USERS_DB` | `""` | Custom path for `users_db.json` (defaults to `server/users_db.json`, or beside `.exe` when packaged) |
| `HPH_TLS_ENABLED` | `true` if cert & key set, else `false` | Enable TLS 1.2+ on TCP and `wss://` on Gateway |
| `HPH_TLS_CERT` | `""` | Path to PEM TLS certificate |
| `HPH_TLS_KEY` | `""` | Path to PEM TLS private key |
| `HPH_UDP_REQUIRE_AUTH` | `1` (`true`) | Require valid session token on UDP `MSG_JOIN`/`MSG_KEEPALIVE`/`MSG_LEAVE` |
| `HPH_CLIENT_QUEUE_SIZE` | `256` | Max bounded outbound messages queued per TCP client |
| `HPH_SEND_TIMEOUT` | `5.0` | Per-client TCP write/drain timeout in seconds |
| `HPH_APP_NAME` | `HPH Meeting – Server` | Server application display name |

### Client (`client/config.py`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HPH_SERVER_HOST` | `127.0.0.1` | Default server host/IP shown on Login screen |
| `HPH_TCP_PORT` | `8888` | Server TCP port |
| `HPH_UDP_PORT_VOICE` | `9999` | Server UDP voice port |
| `HPH_UDP_PORT_VIDEO` | `10000` | Server UDP video port |
| `HPH_GATEWAY_PORT` | `8765` | WebSocket Gateway port |
| `HPH_TLS_ENABLED` | `0` (`false`) | Connect to TCP server over TLS 1.2+ |
| `HPH_TLS_CAFILE` | `""` | Custom CA / self-signed PEM certificate path for TLS verification |
| `HPH_TLS_INSECURE` | `0` (`false`) | Skip TLS certificate & hostname verification (dev/testing only) |

---

## Testing

Run the automated test suite (97 tests) with strict deprecation checks:
```sh
pytest -v -W error::DeprecationWarning
```
Coverage highlights:
- TCP authentication, TLS 1.2+, length-prefixed framing, and input regex validation.
- Concurrent broadcasts and slow-consumer isolation via bounded per-client queues.
- UDP session token authentication, per-source rate limiting, and MTU-1200B video fragment reassembly.
- End-to-end per-room AES-256-GCM + AAD encryption on UDP voice and video payloads.
- WebSocket (`ws://` / `wss://`) gateway end-to-end bridging and pre-auth binary frame gating.
- Tkinter GUI thread-safety and graceful degradation with soft-imported optional media libraries.

---

## Packaging & GitHub Releases (Windows `.exe` / `.zip`)

### Local build (`--onedir` compressed to `.zip`)
Install `pyinstaller` and run the build script:
```sh
pip install pyinstaller
python scripts/build_release.py --version v1.1.0
```
This builds two standalone Windows bundles in `dist/` and packages them into `release/`:
- `release/HPH-Meet-Client-v1.1.0-win64.zip` — unzip and launch `HPH-Meet-Client.exe` (no console window, no Python required).
- `release/HPH-Meet-Server-v1.1.0-win64.zip` — unzip and launch `HPH-Meet-Server.exe` (console server; persists `users_db.json` next to the `.exe`).
- `release/SHA256SUMS.txt` — SHA-256 verification checksums.

### Automatic GitHub Releases
Pushing a version tag triggers `.github/workflows/release.yml`, which runs `pytest`, builds both Windows `--onedir` `.zip` packages, and publishes them automatically to **GitHub Releases**:
```sh
git tag v1.1.0
git push origin v1.1.0
```
