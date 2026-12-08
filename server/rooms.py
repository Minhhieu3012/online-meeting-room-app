from typing import Any, Dict, List, Optional, Tuple

from . import tcp_state


def create_room(room: str) -> bool:
    """Create a room in shared tcp_state.rooms if it does not exist.

    Returns True if a new room was created, False if it already existed.
    """
    if room in tcp_state.rooms:
        return False
    tcp_state.rooms[room] = set()
    return True


def leave_room(username: str) -> Optional[str]:
    """Remove username from their current room and delete the room if empty.

    Returns the room name that was left, or None if the user was not in a room.
    """
    client = tcp_state.clients.get(username)
    room = client.room if client is not None else None
    if room and room in tcp_state.rooms:
        tcp_state.rooms[room].discard(username)
        if not tcp_state.rooms[room]:
            del tcp_state.rooms[room]
    if client is not None:
        client.room = None
    return room


def join_room(username: str, room: str) -> Tuple[Optional[str], List[str]]:
    """Add username to `room`, automatically leaving any different previous room.

    Returns (old_room, current_users) where `old_room` is the previous room left
    (or None) and `current_users` is the sorted list of users currently in `room`.
    """
    client = tcp_state.clients.get(username)
    prev_room = client.room if client is not None else None
    old_room: Optional[str] = None
    if prev_room and prev_room != room:
        old_room = leave_room(username)

    tcp_state.rooms.setdefault(room, set()).add(username)
    if client is not None:
        client.room = room

    return old_room, sorted(tcp_state.rooms[room])


def get_rooms_snapshot() -> List[Dict[str, Any]]:
    """Return a sorted list of room summaries: [{'name': ..., 'users': ...}, ...]."""
    return [
        {"name": name, "users": len(users)}
        for name, users in sorted(tcp_state.rooms.items(), key=lambda kv: kv[0])
    ]


def get_user_room(username: str) -> Optional[str]:
    """Return the current room of username, or None."""
    client = tcp_state.clients.get(username)
    return client.room if client is not None else None


def list_rooms() -> List[str]:
    """Return sorted list of all active room names."""
    return sorted(tcp_state.rooms.keys())


def list_users(room: str) -> List[str]:
    """Return sorted list of usernames in a room."""
    return sorted(tcp_state.rooms.get(room, set()))
