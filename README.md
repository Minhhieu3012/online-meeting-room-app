# 🧑🏻‍💻 HPH Meeting - Online Meeting Application

## Introduction
HPH Meeting is a real-time online meeting application supporting multi-room text chat, direct messages, voice chat, video calling, and a WebSocket gateway.
Built using a Client–Server architecture over TCP and UDP with a modular Tkinter GUI, the project focuses on reliability, low latency, and clean extensibility.

---

## Objectives
- Provide a high-performance, low-latency real-time communication platform.
- Protect control & chat traffic with per-session AES-256-GCM encryption and server-side validation.
- Deliver a responsive, thread-safe Tkinter GUI with graceful degradation when optional audio/video libraries or hardware are absent.

---

## Key Features

### Text Chat & Control (TCP — Port `8888`)
- Length-prefixed (`!I`, max 1 MB) JSON protocol over TCP.
- Plaintext `login` handshake followed by **AES-256-GCM** encrypted frames for all subsequent messages after `login_ok`.
- Room-based group chat (`chat`) and direct messaging (`dm`).
- Server-side session tracking, input validation, and clean disconnect cleanup.

### Voice Chat (UDP — Port `9999`)
- Low-latency audio relay using the `HPH1` UDP binary protocol (`MSG_VOICE`, `MSG_JOIN`, `MSG_LEAVE`, `MSG_KEEPALIVE`).
- Captures and plays 16 kHz, mono, 16-bit PCM audio via PyAudio (20 ms frames).
- Receive-only mode when joining a room with mic off — muting the microphone keeps speaker playback active without flooding silence packets.

### Video Call (UDP — Port `10000`)
- Captures webcam frames → compresses to JPEG → fragments into UDP datagrams with **MTU ≤ 1200 bytes** (`HPH1` outer header + `!IHH` fragment header) → relays by active room.
- Receiver reassembles fragments in order and uses frame IDs / sequence numbers (`seq`) with a reassembly timeout to discard incomplete, corrupted, or stale frames cleanly.
- Supports receive-only mode (even without a webcam) and live camera on/off control (releasing the webcam device when turned off).
- Thread-safe Tkinter rendering via background-thread decode/buffer + main-thread Canvas render loop with Picture-in-Picture local preview.

### Multi-Room & Real-Time Lobby
- Create, join, switch, and leave rooms dynamically; empty rooms are cleaned up automatically.
- **Real-time Lobby push**: Server proactively pushes updated `rooms` statistics to all authenticated clients in the Lobby whenever rooms or participant counts change, backed by a 5-second client fallback refresh.

### Security & Stability
- Login with username + email (auto-register on first login; PBKDF2-HMAC-SHA256 password hashing).
- Per-session **AES-256-GCM** encryption on TCP after `login_ok`; unauthenticated commands are rejected.
- Regex validation on both client and server (`username`, `room`, chat length limit, 1 MB max frame length).
- Non-blocking per-source **UDP token-bucket rate limiting** on both voice and video ports to mitigate packet-flood attacks while preserving low-latency relay for legitimate peers.

### WebSocket Gateway (Port `8765`)
- Bridges WebSocket clients to both TCP and UDP servers:
  - **Text frames**: JSON messages bridged to TCP (plaintext before `login_ok`, AES-256-GCM after `login_ok`).
  - **Binary frames**: 1-byte channel prefix + raw `HPH1` packet:
    - `0x01` ⇄ UDP Voice (`9999`)
    - `0x02` ⇄ UDP Video (`10000`)

---

## Network Ports

| Service | Protocol | Default Port | Description |
| :--- | :--- | :--- | :--- |
| TCP Control & Chat | TCP | `8888` | Login, rooms, participant events, chat, DM (AES-256-GCM after `login_ok`) |
| UDP Voice Relay | UDP | `9999` | `HPH1` PCM audio relay + per-source rate limiting |
| UDP Video Relay | UDP | `10000` | `HPH1` MTU-1200B fragmented JPEG video relay + per-source rate limiting |
| WebSocket Gateway | WS/TCP | `8765` | Text JSON ⇄ TCP and binary `0x01`/`0x02` ⇄ UDP Voice/Video relay |

---

## Architecture
- `main.py`: Unified launcher running TCP server, UDP Voice/Video servers, and WebSocket Gateway together (or individually via `--component`).
- `server/`: Server config (`config.py`), TCP server (`tcp_server.py`), UDP relay + rate limiter (`udp_server.py`), protocol framing (`protocol.py`), auth (`auth.py`), room state (`tcp_state.py`, `rooms.py`, `routing.py`).
- `gateway/`: WebSocket ⇄ TCP/UDP gateway (`ws_gateway.py`).
- `media/`: Real-time UDP voice client with AGC/limiter (`voice_chat.py`) and MTU-1200B video client with shared local webcam support (`video_call.py`).
- `client/`: Modular Tkinter GUI (`__main__.py`, `app.py`, `config.py`, `gui_login.py`, `gui_lobby.py`, `gui_room.py`, `assets/`).

---

## Requirements
- Python 3.8+
- Dependencies (see `requirements.txt`):
  - `cryptography>=42.0` (required for AES-256-GCM)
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
python main.py --component all --host 0.0.0.0 --tcp-port 8888 --udp-port 9999 --udp-video-port 10000 --gateway-port 8765
```
(`--component` supports `all`, `servers`, `tcp`, `udp`, `gateway`.)

### 2. Launch the GUI Client
```sh
python -m client
```
- **Local testing**: The Login screen's **Server IP / Host** field defaults to `127.0.0.1` (configurable via the `HPH_SERVER_HOST` environment variable or `client/config.py`).
- **LAN / VPN testing**: Enter the server machine's LAN or VPN IP address directly in the **Server IP / Host** field on the Login screen before signing in.

---

## Packaging & GitHub Releases (Windows `.exe` / `.zip`)

### Local build (`--onedir` compressed to `.zip`)
Install `pyinstaller` and run the build script:
```sh
pip install pyinstaller
python scripts/build_release.py --version v1.0.0
```
This builds two standalone Windows bundles in `dist/` and packages them into `release/`:
- `release/HPH-Meet-Client-v1.0.0-win64.zip` — unzip and launch `HPH-Meet-Client.exe` (no console window, no Python required).
- `release/HPH-Meet-Server-v1.0.0-win64.zip` — unzip and launch `HPH-Meet-Server.exe` (console server; persists `users_db.json` next to the `.exe`).
- `release/SHA256SUMS.txt` — SHA-256 verification checksums.

### Automatic GitHub Releases
Pushing a version tag triggers `.github/workflows/release.yml`, which runs `pytest`, builds both Windows `--onedir` `.zip` packages, and publishes them automatically to **GitHub Releases**:
```sh
git tag v1.0.0
git push origin v1.0.0
```
