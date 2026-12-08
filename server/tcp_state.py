from dataclasses import dataclass, field
from typing import Dict, Set, Optional
import asyncio


@dataclass
class Client:
    username: str
    writer: asyncio.StreamWriter
    room: Optional[str] = None
    aes_key: Optional[bytes] = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    udp_endpoints: dict = field(default_factory=lambda: {"audio": None, "video": None})


# Global state
clients: Dict[str, Client] = {}
rooms: Dict[str, Set[str]] = {}
