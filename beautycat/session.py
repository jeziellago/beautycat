from __future__ import annotations

import asyncio
import contextlib
from typing import Any, Awaitable, Callable, Optional

from beautycat.adb import Adb
from beautycat.buffer import RingBuffer
from beautycat.parser import LogRecord, LogcatParser
from beautycat.resolver import PackageResolver


SessionListener = Callable[[dict[str, Any]], Awaitable[None]]


class DeviceSession:
    """One logcat stream per device. Owns the subprocess, parser, buffer, resolver."""

    def __init__(self, adb: Adb, serial: str, buffer_size: int = 10_000) -> None:
        self.adb = adb
        self.serial = serial
        self.buffer = RingBuffer(maxlen=buffer_size)
        self.parser = LogcatParser()
        self.resolver = PackageResolver(adb, serial)
        self._task: Optional[asyncio.Task] = None
        self._listeners: set[SessionListener] = set()
        self._lock = asyncio.Lock()
        self._stopped = False
        self._generation = 0
        self.status = "connecting"
        self.status_message = ""

    def add_listener(self, listener: SessionListener) -> None:
        self._listeners.add(listener)

    def add_listener_with_snapshot(self, listener: SessionListener) -> list[LogRecord]:
        snapshot = self.snapshot()
        self._listeners.add(listener)
        return snapshot

    def remove_listener(self, listener: SessionListener) -> None:
        self._listeners.discard(listener)

    def snapshot(self) -> list[LogRecord]:
        return self.buffer.snapshot()

    async def clear(self) -> None:
        """Clear both the device buffer and the local ring buffer."""
        await self.adb.clear_logcat(self.serial)
        self._generation += 1
        self.buffer.clear()
        self.parser = LogcatParser()
        await self._broadcast_event({"type": "reset"})

    async def start(self) -> None:
        async with self._lock:
            if self._task is not None and not self._task.done():
                return
            await self.resolver.start()
            self._stopped = False
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        async with self._lock:
            self._stopped = True
            if self._task is not None:
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await self._task
                self._task = None
            await self.resolver.stop()

    async def _broadcast_event(self, event: dict[str, Any]) -> None:
        if not self._listeners:
            return
        listeners = list(self._listeners)
        for listener in listeners:
            try:
                await listener(event)
            except Exception:
                self._listeners.discard(listener)

    async def _broadcast(self, records: list[LogRecord]) -> None:
        if records:
            await self._broadcast_event(
                {"type": "append", "records": [record.to_dict() for record in records]}
            )

    async def _set_status(self, status: str, message: str = "") -> None:
        if self.status == status and self.status_message == message:
            return
        self.status = status
        self.status_message = message
        await self._broadcast_event(
            {"type": "status", "status": status, "message": message}
        )

    def _annotate(self, record: LogRecord) -> None:
        if record.package is None:
            pkg = self.resolver.get(record.pid)
            if pkg:
                record.package = pkg

    async def _run(self) -> None:
        BATCH_MS = 50
        MAX_BATCH = 200
        backoff = 1.0
        loop = asyncio.get_running_loop()

        while not self._stopped:
            generation = self._generation
            pending: list[LogRecord] = []
            last_flush = loop.time()

            async def flush() -> None:
                nonlocal pending, last_flush, generation
                if not pending:
                    last_flush = loop.time()
                    return
                if generation != self._generation:
                    pending = []
                    generation = self._generation
                    last_flush = loop.time()
                    return
                batch = pending
                pending = []
                last_flush = loop.time()
                await self._broadcast(batch)

            message = "ADB log stream ended."
            try:
                await self._set_status("streaming")
                async for raw in self.adb.stream_logcat(self.serial):
                    if generation != self._generation:
                        pending = []
                        generation = self._generation
                    for record in self.parser.feed(raw):
                        self._annotate(record)
                        self.buffer.append(record)
                        pending.append(record)
                    now = loop.time()
                    if len(pending) >= MAX_BATCH or (now - last_flush) * 1000 >= BATCH_MS:
                        await flush()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                message = str(exc) or "ADB log stream failed."
            finally:
                for record in self.parser.flush():
                    self._annotate(record)
                    self.buffer.append(record)
                    pending.append(record)
                await flush()

            if self._stopped:
                break
            await self._set_status("reconnecting", message)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 8.0)


class SessionManager:
    """Holds DeviceSession instances keyed by serial."""

    def __init__(self, adb: Adb, buffer_size: int = 10_000) -> None:
        self.adb = adb
        self.buffer_size = buffer_size
        self._sessions: dict[str, DeviceSession] = {}
        self._lock = asyncio.Lock()

    async def get_or_create(self, serial: str) -> DeviceSession:
        async with self._lock:
            session = self._sessions.get(serial)
            if session is None:
                session = DeviceSession(self.adb, serial, buffer_size=self.buffer_size)
                self._sessions[serial] = session
            await session.start()
            return session

    async def stop_all(self) -> None:
        async with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
        await asyncio.gather(*(s.stop() for s in sessions), return_exceptions=True)
