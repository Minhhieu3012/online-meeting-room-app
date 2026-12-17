"""FastAPI application factory with lifespan management, metrics, and structured logging."""
from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI, Request, Response

from backend.api.metrics import JsonLogFormatter, MetricsRegistry
from backend.api.routers import auth, health, messages, rooms
from backend.db.session import Database
from backend.redis_store import StateStore, create_state_store
from backend.settings import BackendSettings

_api_logger = logging.getLogger("hph.api")


def _configure_api_logger(use_json: bool) -> None:
    if _api_logger.handlers:
        return
    handler = logging.StreamHandler()
    if use_json:
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    _api_logger.addHandler(handler)
    _api_logger.setLevel(logging.INFO)
    _api_logger.propagate = False


def create_app(
    settings: Optional[BackendSettings] = None,
    db: Optional[Database] = None,
    state_store: Optional[StateStore] = None,
) -> FastAPI:
    resolved_settings = settings or BackendSettings.from_env()
    _configure_api_logger(resolved_settings.log_json)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        owns_db = app.state.db is None
        owns_store = app.state.state_store is None
        if owns_db:
            app.state.db = Database(resolved_settings.database_url)
        if owns_store:
            app.state.state_store = create_state_store(resolved_settings.redis_url)
        try:
            yield
        finally:
            if owns_store and app.state.state_store is not None:
                await app.state.state_store.close()
                app.state.state_store = None
            if owns_db and app.state.db is not None:
                await app.state.db.dispose()
                app.state.db = None

    app = FastAPI(
        title="HPH Meeting Control Plane API",
        version="2.0.0",
        lifespan=lifespan,
    )
    app.state.settings = resolved_settings
    app.state.metrics = MetricsRegistry()
    app.state.db = db
    app.state.state_store = state_store

    @app.middleware("http")
    async def observability_middleware(
        request: Request,
        call_next: Callable[[Request], Awaitable[Response]],
    ) -> Response:
        request_id = request.headers.get("X-Request-ID") or uuid.uuid4().hex
        start = time.perf_counter()
        status_code = 500
        try:
            response = await call_next(request)
            status_code = response.status_code
        except Exception:
            duration = time.perf_counter() - start
            route = request.scope.get("route")
            metric_path = getattr(route, "path", None) or "__unmatched__"
            app.state.metrics.record_request(request.method, metric_path, status_code, duration)
            _api_logger.exception(
                "HTTP request failed",
                extra={
                    "request_id": request_id,
                    "method": request.method,
                    "path": metric_path,
                    "status": status_code,
                    "duration_ms": round(duration * 1000.0, 2),
                },
            )
            raise

        duration = time.perf_counter() - start
        route = request.scope.get("route")
        metric_path = getattr(route, "path", None) or "__unmatched__"
        app.state.metrics.record_request(request.method, metric_path, status_code, duration)
        response.headers["X-Request-ID"] = request_id
        _api_logger.info(
            "HTTP request handled",
            extra={
                "request_id": request_id,
                "method": request.method,
                "path": metric_path,
                "status": status_code,
                "duration_ms": round(duration * 1000.0, 2),
            },
        )
        return response

    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(rooms.router)
    app.include_router(messages.router)
    return app
