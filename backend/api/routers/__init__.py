"""API routers for authentication, rooms, messages, and operational endpoints."""
from __future__ import annotations

from backend.api.routers import auth, health, messages, rooms

__all__ = ["auth", "health", "messages", "rooms"]
