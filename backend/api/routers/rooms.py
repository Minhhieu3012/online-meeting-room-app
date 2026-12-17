"""Meeting room CRUD endpoints enriched with live presence counts."""
from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user, get_db_session, get_settings, get_state_store
from backend.api.schemas import CreateRoomRequest, RoomListResponse, RoomResponse
from backend.db.models import Room, User
from backend.db.repositories import DuplicateResourceError, RoomRepository
from backend.redis_store import ROOMS_EVENTS_CHANNEL, StateStore
from backend.settings import BackendSettings

router = APIRouter(prefix="/api/v1/rooms", tags=["rooms"])


def _to_room_response(room: Room, active_users: int) -> RoomResponse:
    return RoomResponse(
        id=room.id,
        name=room.name,
        created_by_id=room.created_by_id,
        is_active=room.is_active,
        active_users=active_users,
        created_at=room.created_at,
    )


@router.post("", status_code=status.HTTP_201_CREATED, response_model=RoomResponse)
async def create_room(
    body: CreateRoomRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    state_store: Annotated[StateStore, Depends(get_state_store)],
    settings: Annotated[BackendSettings, Depends(get_settings)],
) -> RoomResponse:
    repo = RoomRepository(session)
    try:
        room = await repo.create_room(body.name, created_by_id=current_user.id)
    except DuplicateResourceError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Room '{body.name}' already exists",
        ) from exc

    await session.commit()
    await state_store.publish_event(
        ROOMS_EVENTS_CHANNEL,
        {
            "origin_node": settings.node_id,
            "type": "rooms",
            "action": "created",
            "room": room.name,
            "created_by": current_user.username,
        },
    )
    return _to_room_response(room, active_users=0)


@router.get("", status_code=status.HTTP_200_OK, response_model=RoomListResponse)
async def list_rooms(
    _current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    state_store: Annotated[StateStore, Depends(get_state_store)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> RoomListResponse:
    rooms, total = await RoomRepository(session).list_rooms(limit=limit, offset=offset)
    active_counts = await state_store.get_active_rooms()
    items = [_to_room_response(room, active_counts.get(room.name, 0)) for room in rooms]
    return RoomListResponse(items=items, total=total, limit=limit, offset=offset)


@router.get("/{name}", status_code=status.HTTP_200_OK, response_model=RoomResponse)
async def get_room(
    name: str,
    _current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    state_store: Annotated[StateStore, Depends(get_state_store)],
) -> RoomResponse:
    room = await RoomRepository(session).get_by_name(name)
    if room is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Room '{name}' not found")
    active_users = len(await state_store.get_room_users(room.name))
    return _to_room_response(room, active_users=active_users)


@router.delete("/{name}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_room(
    name: str,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    state_store: Annotated[StateStore, Depends(get_state_store)],
    settings: Annotated[BackendSettings, Depends(get_settings)],
) -> Response:
    repo = RoomRepository(session)
    room = await repo.get_by_name(name)
    if room is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Room '{name}' not found")
    if room.created_by_id is not None and room.created_by_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the room creator can delete this room",
        )
    await repo.delete_room(name)
    await session.commit()
    await state_store.publish_event(
        ROOMS_EVENTS_CHANNEL,
        {
            "origin_node": settings.node_id,
            "type": "rooms",
            "action": "deleted",
            "room": name,
            "deleted_by": current_user.username,
        },
    )
    return Response(status_code=status.HTTP_204_NO_CONTENT)
