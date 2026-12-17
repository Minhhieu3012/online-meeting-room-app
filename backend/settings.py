"""Environment-driven settings for HPH Meeting backend services."""
from __future__ import annotations

import logging
import os
import secrets
import socket
from dataclasses import dataclass

logger = logging.getLogger(__name__)


def _parse_bool(raw: str | None, *, default: bool) -> bool:
    if raw is None or not raw.strip():
        return default
    val = raw.strip().lower()
    if val in {"1", "true", "yes", "on"}:
        return True
    if val in {"0", "false", "no", "off"}:
        return False
    return default


def _parse_int(raw: str | None, *, default: int) -> int:
    if raw is None or not raw.strip():
        return default
    return int(raw.strip())


@dataclass(frozen=True)
class BackendSettings:
    database_url: str = "sqlite+aiosqlite:///./hph_meet.db"
    redis_url: str = ""
    jwt_secret: str = ""
    jwt_algorithm: str = "HS256"
    jwt_expire_minutes: int = 60
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    log_json: bool = True
    node_id: str = ""

    @classmethod
    def from_env(cls) -> BackendSettings:
        database_url = os.getenv("HPH_DATABASE_URL", "").strip() or cls.database_url
        redis_url = os.getenv("HPH_REDIS_URL", "").strip()

        jwt_secret = os.getenv("HPH_JWT_SECRET", "").strip()
        if not jwt_secret:
            jwt_secret = secrets.token_hex(32)
            logger.warning(
                "HPH_JWT_SECRET is not set; generated ephemeral random JWT secret for this process."
            )

        jwt_algorithm = os.getenv("HPH_JWT_ALGORITHM", "").strip() or cls.jwt_algorithm
        jwt_expire_minutes = _parse_int(
            os.getenv("HPH_JWT_EXPIRE_MINUTES"), default=cls.jwt_expire_minutes
        )
        api_host = os.getenv("HPH_API_HOST", "").strip() or cls.api_host
        api_port = _parse_int(os.getenv("HPH_API_PORT"), default=cls.api_port)
        log_json = _parse_bool(os.getenv("HPH_LOG_JSON"), default=cls.log_json)
        node_id = os.getenv("HPH_NODE_ID", "").strip() or f"{socket.gethostname()}-{os.getpid()}"

        return cls(
            database_url=database_url,
            redis_url=redis_url,
            jwt_secret=jwt_secret,
            jwt_algorithm=jwt_algorithm,
            jwt_expire_minutes=jwt_expire_minutes,
            api_host=api_host,
            api_port=api_port,
            log_json=log_json,
            node_id=node_id,
        )
