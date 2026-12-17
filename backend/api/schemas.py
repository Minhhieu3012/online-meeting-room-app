"""Pydantic v2 request and response schemas for the FastAPI control plane."""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

USERNAME_RE = r"^[A-Za-z0-9_.-]{3,20}$"
ROOM_RE = r"^[A-Za-z0-9_.-]{1,32}$"
MAX_CHAT_LEN = 2000


class RegisterRequest(BaseModel):
    username: str = Field(..., pattern=USERNAME_RE)
    password: str = Field(..., min_length=4, max_length=128)
    email: Optional[str] = Field(default=None, max_length=255)


class LoginRequest(BaseModel):
    username: str = Field(..., min_length=1, max_length=20)
    password: str = Field(..., min_length=1, max_length=128)


class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_in: int


class UserResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    email: Optional[str]
    is_active: bool
    created_at: datetime


class CreateRoomRequest(BaseModel):
    name: str = Field(..., pattern=ROOM_RE)


class RoomResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    created_by_id: Optional[int]
    is_active: bool
    active_users: int = 0
    created_at: datetime


class RoomListResponse(BaseModel):
    items: list[RoomResponse]
    total: int
    limit: int
    offset: int


class CreateMessageRequest(BaseModel):
    content: str = Field(..., min_length=1, max_length=MAX_CHAT_LEN)


class MessageResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    room_id: int
    sender_id: Optional[int]
    sender_username: str
    content: str
    created_at: datetime


class MessageListResponse(BaseModel):
    items: list[MessageResponse]
    limit: int
    next_before_id: Optional[int]


class HealthResponse(BaseModel):
    status: str
    service: str = "hph-meet-api"


class ReadyResponse(BaseModel):
    status: str
    database: bool
    redis: bool
