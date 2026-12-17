"""
Config cho CLIENT – chạy trên máy client (`python -m client`).
Mặc định kết nối server cục bộ ("127.0.0.1"), có thể ghi đè qua biến môi trường
HPH_SERVER_HOST hoặc nhập trực tiếp Server IP trên màn hình đăng nhập.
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


SERVER_HOST = _env_str("HPH_SERVER_HOST", "127.0.0.1")

TCP_PORT = _env_int("HPH_TCP_PORT", 8888)
UDP_PORT_VOICE = _env_int("HPH_UDP_PORT_VOICE", 9999)
UDP_PORT_VIDEO = _env_int("HPH_UDP_PORT_VIDEO", 10000)

UDP_PORT = UDP_PORT_VOICE

GATEWAY_PORT = _env_int("HPH_GATEWAY_PORT", 8765)
WS_PORT = GATEWAY_PORT

TLS_ENABLED = _env_bool("HPH_TLS_ENABLED", False)
TLS_CAFILE = _env_str("HPH_TLS_CAFILE", "")
TLS_INSECURE = _env_bool("HPH_TLS_INSECURE", False)

APP_NAME = "HPH Meeting – Client"
