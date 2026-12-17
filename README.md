# 🧑🏻‍💻 HPH Meeting - Online Meeting Application

[![CI](https://github.com/Minhhieu3012/online-meeting-room-app/actions/workflows/ci.yml/badge.svg)](https://github.com/Minhhieu3012/online-meeting-room-app/actions/workflows/ci.yml)
[![Release](https://github.com/Minhhieu3012/online-meeting-room-app/actions/workflows/release.yml/badge.svg)](https://github.com/Minhhieu3012/online-meeting-room-app/actions/workflows/release.yml)
[![Latest Release](https://img.shields.io/github/v/release/Minhhieu3012/online-meeting-room-app)](https://github.com/Minhhieu3012/online-meeting-room-app/releases/latest)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue.svg)](https://www.python.org/downloads/)

## Introduction
HPH Meeting is a real-time online meeting application supporting multi-room text chat, direct messages, voice chat, video calling, a WebSocket gateway, and a production FastAPI REST Control Plane.
It pairs a low-latency TCP (TLS 1.2+) / UDP media plane and modular Tkinter GUI with async PostgreSQL persistence (SQLAlchemy 2.0 + Alembic), Redis presence & multi-node Pub/Sub, and containerized Docker Compose deployment.

---

## Objectives
- Provide a high-performance, low-latency real-time communication platform.
- Protect control, chat, and media traffic with TLS 1.2+, per-session & per-room AES-256-GCM encryption, UDP session token authentication, JWT API auth, and server-side validation.
- Persist users, rooms, chat history, and meeting sessions cleanly with async PostgreSQL + Alembic migrations and Redis-backed multi-node state sync.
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

### Production Backend Stack
- **FastAPI REST Control Plane (Port `8000`)**: JWT auth (`/api/v1/auth/register`, `/login`, `/me`), Rooms CRUD + offset pagination (`/api/v1/rooms`), persisted Chat History + cursor pagination (`/api/v1/rooms/{name}/messages`), interactive Swagger UI (`/docs`), `/health`, `/ready`, Prometheus `/metrics`, and structured JSON logs with `X-Request-ID` tracing.
- **PostgreSQL + Async SQLAlchemy 2.0 + Alembic**: Relational persistence (`users`, `rooms`, `chat_messages`, `meeting_sessions`) supporting async `asyncpg` (PostgreSQL) and `aiosqlite` (local/test) drivers with versioned async Alembic migrations (`alembic upgrade head`).
- **Redis Presence & Multi-Node Pub/Sub**: Distributed session TTL, active room presence, and horizontal cross-node event sync (`MultiNodeEventBridge` with self-echo filtering), with zero-infra `InMemoryStateStore` fallback for local dev/tests.
- **Docker & Docker Compose**: Multi-stage non-root `Dockerfile` (`python:3.12-slim`) + `docker-compose.yml` orchestrating `postgres`, `redis`, `api`, and `realtime`.

---

## Network Ports

| Service | Protocol | Default Port | Description |
| :--- | :--- | :--- | :--- |
| FastAPI Control Plane | HTTP | `8000` | JWT auth, Rooms CRUD, Chat history, Swagger (`/docs`), `/health`, `/ready`, `/metrics` |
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
    http["HTTP / REST Client"]
    api["FastAPI Control Plane (8000: JWT, REST, /metrics)"]
    pg["PostgreSQL (5432: Async SQLAlchemy 2.0 + Alembic)"]
    redis["Redis (6379: Presence, Sessions, Multi-Node Pub/Sub)"]
    gw["WebSocket Gateway (8765: ws/wss)"]
    tcp["TCP Control Server (8888: TLS 1.2+, AES-256-GCM, bounded queues)"]
    state["Async Auth and Room State (asyncio.to_thread PBKDF2, per-room media keys)"]
    voice["UDP Voice Relay (9999: HPH1, token auth, rate limiter)"]
    video["UDP Video Relay (10000: HPH1, token auth, rate limiter)"]

    http -->|"REST + JWT"| api
    api -->|"asyncpg / aiosqlite"| pg
    api -->|"Presence & Pub/Sub"| redis
    tk -->|"TCP / TLS + AES-256-GCM"| tcp
    tk -->|"E2E AES-256-GCM+AAD"| voice
    tk -->|"E2E AES-256-GCM+AAD (MTU 1200B)"| video
    ws -->|"Text JSON, Binary 0x01/0x02"| gw
    gw -->|"TCP / TLS"| tcp
    gw -->|"0x01 UDP"| voice
    gw -->|"0x02 UDP"| video
    tcp -->|"Auth, rooms, media keys"| state
    tcp -.->|"MultiNodeEventBridge"| redis
    state -.->|"Session tokens"| voice
    state -.->|"Session tokens"| video
```

- `main.py`: Unified launcher running TCP server, UDP Voice/Video servers, and WebSocket Gateway together (or individually via `--component`).
- `backend/`: FastAPI REST Control Plane (`api/`), environment settings (`settings.py`), async SQLAlchemy 2.0 models & repositories (`db/`), Redis / in-memory `StateStore` (`redis_store.py`), and `MultiNodeEventBridge` (`realtime_bridge.py`).
- `alembic/`: Async Alembic schema migrations (`alembic.ini`, `alembic/env.py`, `alembic/versions/`).
- `server/`: Server config (`config.py`), TLS 1.2+ context & self-signed cert helper (`tls.py`), TCP server (`tcp_server.py`), UDP relay + token auth + rate limiter (`udp_server.py`), protocol framing (`protocol.py`), async thread-safe auth (`auth.py`), room state & bounded broadcast routing (`tcp_state.py`, `rooms.py`, `routing.py`), crypto utilities (`utils.py`).
- `gateway/`: WebSocket (`ws://` / `wss://`) ⇄ TCP/UDP gateway (`ws_gateway.py`).
- `media/`: Real-time encrypted UDP voice client with AGC/limiter (`voice_chat.py`) and MTU-1200B encrypted video client with shared local webcam support (`video_call.py`).
- `client/`: Modular Tkinter GUI (`__main__.py`, `app.py`, `config.py`, `theme.py`, `gui_login.py`, `gui_lobby.py`, `gui_room.py`, `assets/`).

---

## Control Plane REST API

Base URL: `http://localhost:8000` (Swagger UI at `/docs`, OpenAPI JSON at `/openapi.json`).

| Method | Endpoint | Auth | Description |
| :--- | :--- | :--- | :--- |
| `POST` | `/api/v1/auth/register` | Public | Register a new user (`201 Created`, `409` on duplicate) |
| `POST` | `/api/v1/auth/login` | Public | Authenticate credentials and issue JWT bearer token |
| `GET` | `/api/v1/auth/me` | JWT | Return the authenticated user profile |
| `POST` | `/api/v1/rooms` | JWT | Create a room and publish room event (`201 Created`) |
| `GET` | `/api/v1/rooms` | JWT | List rooms (`limit`, `offset`) with live `active_users` counts |
| `GET` | `/api/v1/rooms/{name}` | JWT | Fetch room details and live participant count |
| `DELETE` | `/api/v1/rooms/{name}` | JWT (owner) | Delete room and cascade messages (`204 No Content`) |
| `GET` | `/api/v1/rooms/{name}/messages` | JWT | Fetch chat history (`limit`, `before_id` cursor pagination) |
| `POST` | `/api/v1/rooms/{name}/messages` | JWT | Persist chat message and publish to room Pub/Sub channel |
| `GET` | `/health` | Public | Liveness probe (`200 OK`) |
| `GET` | `/ready` | Public | Readiness probe verifying DB & Redis (`200 OK` / `503`) |
| `GET` | `/metrics` | Public | Prometheus metrics (`hph_http_requests_total`, `hph_active_rooms`) |

---

## Requirements
- Python 3.9+ (recommended: Python 3.12+, matching CI)
- **Backend Control Plane (`requirements-backend.txt`)**: `fastapi`, `uvicorn[standard]`, `sqlalchemy[asyncio]`, `alembic`, `asyncpg`, `aiosqlite`, `redis`, `PyJWT`, `pydantic`, `httpx`, `cryptography`, `websockets`.
- **Realtime Server & Desktop Client (`requirements.txt`)**:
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
- **Backend Control Plane**:
  ```sh
  pip install -r requirements-backend.txt
  ```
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

## Docker Quick Start (Full Backend Stack)

### 1. Run with Docker Compose (`postgres` + `redis` + `api` + `realtime`)
```sh
cp .env.example .env
docker compose up --build
```
- `api` automatically runs `alembic upgrade head` and serves the FastAPI Control Plane on `http://localhost:8000` (Swagger UI: `http://localhost:8000/docs`, metrics: `http://localhost:8000/metrics`).
- `realtime` runs TCP (`8888`), WebSocket Gateway (`8765`), UDP Voice (`9999`), and UDP Video (`10000`).
- `postgres` (PostgreSQL 16) and `redis` (Redis 7) start with healthchecks before `api` and `realtime`.

### 2. Run the FastAPI Control Plane Locally (Zero External Infra)
Uses local SQLite (`sqlite+aiosqlite:///./hph_meet.db`) and `InMemoryStateStore` by default when `HPH_DATABASE_URL` and `HPH_REDIS_URL` are unset:
```sh
pip install -r requirements-backend.txt
alembic upgrade head
python -m backend.api
```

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

See [`.env.example`](.env.example) for a complete template covering Docker Compose (`POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB`), the Backend Control Plane, and the Realtime Server/Client.

### Backend Control Plane, Database & Redis (`backend/settings.py`)

| Variable | Default | Description |
| :--- | :--- | :--- |
| `HPH_DATABASE_URL` | `sqlite+aiosqlite:///./hph_meet.db` | Async SQLAlchemy URL (`postgresql+asyncpg://...` or `sqlite+aiosqlite://...`) |
| `HPH_REDIS_URL` | `""` | Redis URL (`redis://localhost:6379/0`); empty falls back to `InMemoryStateStore` |
| `HPH_JWT_SECRET` | random 32-byte hex (ephemeral) | HMAC signing secret for JWT access tokens (set a persistent secret in production) |
| `HPH_JWT_ALGORITHM` | `HS256` | JWT signing algorithm |
| `HPH_JWT_EXPIRE_MINUTES` | `60` | JWT access token lifetime in minutes |
| `HPH_API_HOST` | `0.0.0.0` | FastAPI Control Plane bind host |
| `HPH_API_PORT` | `8000` | FastAPI Control Plane port |
| `HPH_LOG_JSON` | `1` (`true`) | Emit structured single-line JSON logs with `X-Request-ID` |
| `HPH_NODE_ID` | `<hostname>-<pid>` | Node identifier for `MultiNodeEventBridge` self-echo filtering |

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

Run linting, static typechecking, and the automated test suite with strict deprecation checks and coverage (matching [`.github/workflows/ci.yml`](.github/workflows/ci.yml)):
```sh
ruff check backend server gateway tests
mypy backend
pytest -v -W error::DeprecationWarning --cov=backend --cov=server --cov=gateway --cov-report=term-missing
```
Coverage highlights:
- FastAPI Control Plane JWT auth, Rooms CRUD + pagination, persisted Chat History cursor pagination, `/health`, `/ready`, `/metrics`, and `X-Request-ID` propagation.
- Async SQLAlchemy 2.0 repositories and programmatic Alembic `upgrade head` / `downgrade base` migrations.
- Redis & `InMemoryStateStore` session TTL, room presence, and `MultiNodeEventBridge` cross-node Pub/Sub sync without self-echo.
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
