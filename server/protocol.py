import asyncio
import json
import struct
from typing import Optional

from .utils import CRYPTO_AVAILABLE, aes_decrypt, aes_encrypt

MAX_MSG_SIZE = 1 * 1024 * 1024  # 1 MB


async def send_msg(writer: asyncio.StreamWriter, obj: dict):
    data = json.dumps(obj).encode("utf-8")
    writer.write(struct.pack("!I", len(data)) + data)
    await writer.drain()


async def read_msg(reader: asyncio.StreamReader):
    header = await reader.readexactly(4)
    (ln,) = struct.unpack("!I", header)
    if ln > MAX_MSG_SIZE:
        raise ValueError("Message too large")
    data = await reader.readexactly(ln)
    return json.loads(data.decode("utf-8"))


async def send_msg_secure(writer: asyncio.StreamWriter, obj: dict, key: bytes):
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("send_msg_secure: 'cryptography' chưa được cài")
    plaintext = json.dumps(obj).encode("utf-8")
    blob = aes_encrypt(plaintext, key)
    writer.write(struct.pack("!I", len(blob)) + blob)
    await writer.drain()


async def read_msg_secure(reader: asyncio.StreamReader, key: bytes):
    if not CRYPTO_AVAILABLE:
        raise RuntimeError("read_msg_secure: 'cryptography' chưa được cài")
    header = await reader.readexactly(4)
    (ln,) = struct.unpack("!I", header)
    if ln > MAX_MSG_SIZE:
        raise ValueError("Message too large")
    blob = await reader.readexactly(ln)
    plaintext = aes_decrypt(blob, key)
    return json.loads(plaintext.decode("utf-8"))


async def read_any(reader, key: Optional[bytes]):
    if key:
        return await read_msg_secure(reader, key)
    return await read_msg(reader)


async def send_any(writer, obj: dict, key: Optional[bytes]):
    if key:
        return await send_msg_secure(writer, obj, key)
    return await send_msg(writer, obj)
