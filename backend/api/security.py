"""JWT access token helpers backed by PyJWT."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

import jwt


class TokenError(Exception):
    """Raised when a JWT access token is invalid, expired, or has an unexpected type."""


def create_access_token(
    user_id: int,
    username: str,
    *,
    secret: str,
    algorithm: str = "HS256",
    expire_minutes: int = 60,
) -> str:
    now = datetime.now(timezone.utc)
    payload: dict[str, Any] = {
        "sub": str(user_id),
        "username": username,
        "type": "access",
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(minutes=expire_minutes)).timestamp()),
    }
    return str(jwt.encode(payload, secret, algorithm=algorithm))


def decode_access_token(
    token: str,
    *,
    secret: str,
    algorithm: str = "HS256",
) -> dict[str, Any]:
    try:
        payload = jwt.decode(token, secret, algorithms=[algorithm])
    except jwt.PyJWTError as exc:
        raise TokenError("Invalid or expired access token") from exc

    if not isinstance(payload, dict) or payload.get("type") != "access" or not payload.get("sub"):
        raise TokenError("Invalid access token payload")
    return payload
