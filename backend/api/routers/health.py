"""Operational endpoints: liveness (/health), readiness (/ready), and Prometheus (/metrics)."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from fastapi.responses import JSONResponse

from backend.api.deps import get_db, get_metrics, get_state_store
from backend.api.metrics import PROMETHEUS_CONTENT_TYPE, MetricsRegistry
from backend.api.schemas import HealthResponse, ReadyResponse
from backend.db.session import Database
from backend.redis_store import StateStore

router = APIRouter(tags=["ops"])


@router.get("/health", status_code=status.HTTP_200_OK, response_model=HealthResponse)
async def health() -> HealthResponse:
    return HealthResponse(status="ok")


@router.get("/ready", response_model=ReadyResponse)
async def ready(
    db: Annotated[Database, Depends(get_db)],
    state_store: Annotated[StateStore, Depends(get_state_store)],
) -> Response:
    db_ok = await db.ping()
    try:
        redis_ok = await state_store.ping()
    except Exception:
        redis_ok = False

    if db_ok and redis_ok:
        payload = ReadyResponse(status="ok", database=True, redis=True)
        return JSONResponse(status_code=status.HTTP_200_OK, content=payload.model_dump())

    payload = ReadyResponse(status="degraded", database=db_ok, redis=redis_ok)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=payload.model_dump(),
    )


@router.get("/metrics", status_code=status.HTTP_200_OK)
async def metrics(
    state_store: Annotated[StateStore, Depends(get_state_store)],
    registry: Annotated[MetricsRegistry, Depends(get_metrics)],
) -> Response:
    active_rooms = len(await state_store.get_active_rooms())
    body = registry.render_prometheus(active_rooms=active_rooms)
    return Response(content=body, media_type=PROMETHEUS_CONTENT_TYPE)
