"""Room chat message persistence, cursor pagination, and Pub/Sub fanout."""
from __future__ import annotations

from typing import Annotated, Optional

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from backend.api.deps import get_current_user, get_db_session, get_settings, get_state_store
from backend.api.schemas import CreateMessageRequest, MessageListResponse, MessageResponse
from backend.db.models import User
from backend.db.repositories import MessageRepository, RoomRepository
from backend.redis_store import StateStore, chat_channel
from backend.settings import BackendSettings

router = APIRouter(prefix="/api/v1/rooms", tags=["messages"])


@router.get("/{name}/messages", status_code=status.HTTP_200_OK, response_model=MessageListResponse)
async def list_messages(
    name: str,
    _current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    before_id: Annotated[Optional[int], Query(ge=1)] = None,
) -> MessageListResponse:
    room = await RoomRepository(session).get_by_name(name)
    if room is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Room '{name}' not found")

    # Fetch one extra row to determine whether an older page exists.
    rows = await MessageRepository(session).list_messages(
        room.id,
        limit=limit + 1,
        before_id=before_id,
    )
    has_more = len(rows) > limit
    page = rows[1:] if has_more else rows
    next_before_id = page[0].id if has_more and page else None
    return MessageListResponse(
        items=[MessageResponse.model_validate(msg) for msg in page],
        limit=limit,
        next_before_id=next_before_id,
    )


@router.post("/{name}/messages", status_code=status.HTTP_201_CREATED, response_model=MessageResponse)
async def create_message(
    name: str,
    body: CreateMessageRequest,
    current_user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_db_session)],
    state_store: Annotated[StateStore, Depends(get_state_store)],
    settings: Annotated[BackendSettings, Depends(get_settings)],
) -> MessageResponse:
    room = await RoomRepository(session).get_by_name(name)
    if room is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Room '{name}' not found")

    msg = await MessageRepository(session).create_message(
        room_id=room.id,
        sender_id=current_user.id,
        sender_username=current_user.username,
        content=body.content,
    )
    await session.commit()
    await state_store.publish_event(
        chat_channel(room.name),
        {
            "origin_node": settings.node_id,
            "type": "chat",
            "room": room.name,
            "from": current_user.username,
            "payload": {"text": msg.content},
            "message_id": msg.id,
        },
    )
    return MessageResponse.model_validate(msg)
