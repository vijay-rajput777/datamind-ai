"""Job queue abstraction. ARQ (Redis) in production; inline execution for tests and quick local runs."""

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from typing import Protocol

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings

from app.core.config import Settings

logger = logging.getLogger("datamind.queue")


class JobQueue(Protocol):
    async def enqueue_document(self, document_id: uuid.UUID) -> None: ...
    async def enqueue_schema_description(self, connection_id: uuid.UUID) -> None: ...
    async def enqueue_analysis(self, analysis_id: uuid.UUID) -> None: ...
    async def close(self) -> None: ...


class ArqQueue:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._pool: ArqRedis | None = None

    async def _get(self) -> ArqRedis:
        if self._pool is None:
            self._pool = await create_pool(RedisSettings.from_dsn(self._settings.redis_url))
        return self._pool

    async def enqueue_document(self, document_id: uuid.UUID) -> None:
        pool = await self._get()
        # A fresh job id per call so a reindex is not swallowed by arq's de-duplication.
        await pool.enqueue_job("process_document", str(document_id), _job_id=f"doc-{document_id}-{uuid.uuid4().hex[:8]}")

    async def enqueue_schema_description(self, connection_id: uuid.UUID) -> None:
        pool = await self._get()
        await pool.enqueue_job("describe_schema", str(connection_id), _job_id=f"schema-{connection_id}-{uuid.uuid4().hex[:8]}")

    async def enqueue_analysis(self, analysis_id: uuid.UUID) -> None:
        pool = await self._get()
        await pool.enqueue_job("run_analysis", str(analysis_id), _job_id=f"analysis-{analysis_id}")

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.aclose()


class InlineQueue:
    """Runs jobs as background tasks in the API process. No separate worker needed."""

    def __init__(
        self,
        runner: Callable[[uuid.UUID], Awaitable[None]],
        describe_runner: Callable[[uuid.UUID], Awaitable[object]] | None = None,
        analysis_runner: Callable[[uuid.UUID], Awaitable[object]] | None = None,
    ) -> None:
        self._runner = runner
        self._describe_runner = describe_runner
        self._analysis_runner = analysis_runner
        self._tasks: set[asyncio.Task] = set()

    async def enqueue_document(self, document_id: uuid.UUID) -> None:
        task = asyncio.create_task(self._runner(document_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def enqueue_schema_description(self, connection_id: uuid.UUID) -> None:
        if self._describe_runner is None:
            return
        task = asyncio.create_task(self._describe_runner(connection_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def enqueue_analysis(self, analysis_id: uuid.UUID) -> None:
        if self._analysis_runner is None:
            return
        task = asyncio.create_task(self._analysis_runner(analysis_id))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def drain(self) -> None:
        """Wait for outstanding jobs (tests)."""
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    async def close(self) -> None:
        await self.drain()
