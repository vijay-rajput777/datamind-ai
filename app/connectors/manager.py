"""Cache of live connectors (and therefore their connection pools), keyed by connection id."""

import asyncio
import time
import uuid
from collections.abc import Awaitable, Callable

from app.connectors.base import DatabaseConnector


class ConnectorManager:
    def __init__(self, max_size: int, idle_seconds: int) -> None:
        self._max = max_size
        self._idle = idle_seconds
        self._items: dict[uuid.UUID, tuple[DatabaseConnector, float]] = {}
        self._lock = asyncio.Lock()

    async def get(self, conn_id: uuid.UUID, factory: Callable[[], Awaitable[DatabaseConnector]]) -> DatabaseConnector:
        async with self._lock:
            now = time.monotonic()
            for key in [k for k, (_, used) in self._items.items() if now - used > self._idle]:
                await self._close(key)
            if conn_id in self._items:
                connector, _ = self._items[conn_id]
                self._items[conn_id] = (connector, now)
                return connector
            while len(self._items) >= self._max:  # evict least recently used
                await self._close(min(self._items, key=lambda k: self._items[k][1]))
            connector = await factory()
            self._items[conn_id] = (connector, now)
            return connector

    async def put(self, conn_id: uuid.UUID, connector: DatabaseConnector) -> None:
        async with self._lock:
            await self._close(conn_id)
            while len(self._items) >= self._max:
                await self._close(min(self._items, key=lambda k: self._items[k][1]))
            self._items[conn_id] = (connector, time.monotonic())

    async def evict(self, conn_id: uuid.UUID) -> None:
        async with self._lock:
            await self._close(conn_id)

    async def close_all(self) -> None:
        async with self._lock:
            for key in list(self._items):
                await self._close(key)

    async def _close(self, key: uuid.UUID) -> None:
        entry = self._items.pop(key, None)
        if entry:
            try:
                await entry[0].close()
            except Exception:  # closing must never break callers
                pass

    def __len__(self) -> int:
        return len(self._items)
