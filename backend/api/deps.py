"""FastAPI dependency providers backed strictly by request.app.state."""
from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated, Optional

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.metrics import MetricsRegistry
from backend.api.security import TokenError, decode_access_token
from backend.db.models import User
from backend.db.repositories import UserRepository
from backend.db.session import Database
from backend.redis_store import StateStore
from backend.settings import BackendSettings

_bearer_scheme = HTTPBearer(auto_error=False)
_WWW_AUTH = {"WWW-Authenticate": "Bearer"}


def get_settings(request: Request) -> BackendSettings:
    settings: BackendSettings = request.app.state.settings
    return settings


def get_db(request: Request) -> Database:
    db: Database = request.app.state.db
    return db


def get_state_store(request: Request) -> StateStore:
    store: StateStore = request.app.state.state_store
    return store


def get_metrics(request: Request) -> MetricsRegistry:
    metrics: MetricsRegistry = request.app.state.metrics
    return metrics


async def get_db_session(request: Request) -> AsyncIterator[AsyncSession]:
    db: Database = request.app.state.db
    async with db.session() as session:
        yield session


async def get_current_user(
    credentials: Annotated[Optional[HTTPAuthorizationCredentials], Depends(_bearer_scheme)],
    settings: Annotated[BackendSettings, Depends(get_settings)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
) -> User:
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing authentication token",
            headers=_WWW_AUTH,
        )

    try:
        payload = decode_access_token(
            credentials.credentials,
            secret=settings.jwt_secret,
            algorithm=settings.jwt_algorithm,
        )
        user_id = int(payload["sub"])
    except (TokenError, KeyError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token",
            headers=_WWW_AUTH,
        ) from exc

    user = await UserRepository(session).get_by_id(user_id)
    if user is None or not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User not found or inactive",
            headers=_WWW_AUTH,
        )
    return user
