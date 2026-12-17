import asyncio
import logging
from dataclasses import dataclass, field
from typing import Dict, Optional, Set

from . import config
from .protocol import send_any

logger = logging.getLogger("TCPState")

_DEFAULT_QUEUE_SIZE = 256
_DEFAULT_SEND_TIMEOUT = 5.0


@dataclass
class Client:
    username: str
    writer: asyncio.StreamWriter
    room: Optional[str] = None
    aes_key: Optional[bytes] = None
    write_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    udp_endpoints: dict = field(default_factory=lambda: {"audio": None, "video": None})
    send_queue: Optional[asyncio.Queue] = None
    writer_task: Optional[asyncio.Task] = None
    max_queue_size: int = _DEFAULT_QUEUE_SIZE
    send_timeout: float = _DEFAULT_SEND_TIMEOUT

    def _close_writer(self) -> None:
        try:
            if not self.writer.is_closing():
                self.writer.close()
        except Exception:
            pass

    def _resolve_send_timeout(self, override: Optional[float] = None) -> float:
        if override is not None:
            return float(override)
        if self.send_timeout != _DEFAULT_SEND_TIMEOUT:
            return float(self.send_timeout)
        return float(getattr(config, "SEND_TIMEOUT", _DEFAULT_SEND_TIMEOUT))

    def start_writer(
        self,
        *,
        max_queue_size: Optional[int] = None,
        send_timeout: Optional[float] = None,
    ) -> asyncio.Task:
        """Start the bounded per-client outbound queue and background writer task."""
        if self.writer_task is not None and not self.writer_task.done():
            return self.writer_task

        if max_queue_size is not None:
            qsize = int(max_queue_size)
        elif self.max_queue_size != _DEFAULT_QUEUE_SIZE:
            qsize = int(self.max_queue_size)
        else:
            qsize = int(getattr(config, "CLIENT_QUEUE_SIZE", _DEFAULT_QUEUE_SIZE))

        self.max_queue_size = qsize
        self.send_timeout = self._resolve_send_timeout(send_timeout)
        self.send_queue = asyncio.Queue(maxsize=self.max_queue_size)
        self.writer_task = asyncio.create_task(
            self._writer_loop(),
            name=f"client-writer-{self.username}",
        )
        return self.writer_task

    async def _writer_loop(self) -> None:
        queue = self.send_queue
        if queue is None:
            return
        try:
            while True:
                item = await queue.get()
                try:
                    if item is None:
                        break
                    obj, encrypt = item
                    key = self.aes_key if encrypt is None else (self.aes_key if encrypt else None)
                    async with self.write_lock:
                        if self.writer.is_closing():
                            break
                        await asyncio.wait_for(
                            send_any(self.writer, obj, key),
                            timeout=self.send_timeout,
                        )
                finally:
                    queue.task_done()
        except asyncio.TimeoutError:
            logger.warning(
                "Write timeout (%.2fs) for %s; closing writer",
                self.send_timeout,
                self.username,
            )
            self._close_writer()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Writer loop failed for %s: %s", self.username, exc)
            self._close_writer()

    def enqueue(self, obj: dict, *, encrypt: Optional[bool] = None) -> bool:
        """Non-blocking enqueue to the client's writer task. Closes slow consumers on overflow."""
        if (
            self.send_queue is None
            or self.writer_task is None
            or self.writer_task.done()
            or self.writer.is_closing()
        ):
            return False
        try:
            self.send_queue.put_nowait((obj, encrypt))
            return True
        except asyncio.QueueFull:
            logger.warning(
                "Slow consumer %s: outbound queue full (maxsize=%d); closing writer",
                self.username,
                self.max_queue_size,
            )
            self._close_writer()
            return False

    async def stop_writer(self, *, drain: bool = True, timeout: float = 1.0) -> None:
        """Stop the background writer task, optionally draining queued messages first."""
        task = self.writer_task
        try:
            if task is None:
                return
            if task.done():
                if not task.cancelled():
                    task.exception()
                return

            if drain and self.send_queue is not None:
                try:
                    self.send_queue.put_nowait(None)
                except asyncio.QueueFull:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    return
                try:
                    await asyncio.wait_for(task, timeout=timeout)
                except asyncio.TimeoutError:
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            else:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        finally:
            self.writer_task = None


# Global state
clients: Dict[str, Client] = {}
rooms: Dict[str, Set[str]] = {}
room_keys: Dict[str, bytes] = {}
