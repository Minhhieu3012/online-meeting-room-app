"""
Config cho SERVER – chạy trên máy chủ (main.py).
Đọc cấu hình từ biến môi trường với giá trị mặc định tương thích ngược.
"""
import os


def _env_str(name: str, default: str) -> str:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip()


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid float for {name}: {raw!r}") from exc


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    raise ValueError(f"Invalid boolean for {name}: {raw!r}")


# Server host: lắng nghe trên mọi IP
SERVER_HOST = _env_str("HPH_SERVER_HOST", "0.0.0.0")
TCP_PORT = _env_int("HPH_TCP_PORT", 8888)

# UDP media ports
UDP_PORT_VOICE = _env_int("HPH_UDP_PORT_VOICE", 9999)
UDP_PORT_VIDEO = _env_int("HPH_UDP_PORT_VIDEO", 10000)

# Backward compat (nếu code cũ gọi UDP_PORT)
UDP_PORT = UDP_PORT_VOICE

# WebSocket Gateway
GATEWAY_PORT = _env_int("HPH_GATEWAY_PORT", 8765)
WS_PORT = GATEWAY_PORT

# Storage & Security
USERS_DB_PATH = _env_str("HPH_USERS_DB", "")
TLS_CERTFILE = _env_str("HPH_TLS_CERT", "")
TLS_KEYFILE = _env_str("HPH_TLS_KEY", "")
TLS_ENABLED = _env_bool("HPH_TLS_ENABLED", bool(TLS_CERTFILE and TLS_KEYFILE))
UDP_REQUIRE_AUTH = _env_bool("HPH_UDP_REQUIRE_AUTH", True)

# Outbound queue & timeouts
CLIENT_QUEUE_SIZE = _env_int("HPH_CLIENT_QUEUE_SIZE", 256)
SEND_TIMEOUT = _env_float("HPH_SEND_TIMEOUT", 5.0)

APP_NAME = _env_str("HPH_APP_NAME", "HPH Meeting – Server")
