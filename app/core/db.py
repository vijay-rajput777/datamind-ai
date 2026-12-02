"""Async SQLAlchemy engine/session management for the application database."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import Settings


class Database:
    def __init__(self, settings: Settings) -> None:
        url = settings.database_url
        if url.startswith("sqlite"):  # in-memory SQLite is used by the unit tests only
            self.engine: AsyncEngine = create_async_engine(
                url, poolclass=StaticPool, connect_args={"check_same_thread": False}
            )
        else:
            self.engine = create_async_engine(
                url, pool_size=settings.db_pool_size, max_overflow=5, pool_pre_ping=True, pool_recycle=1800
            )
        self._factory = async_sessionmaker(self.engine, expire_on_commit=False)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        """Short-lived session. Callers commit explicitly; uncommitted work is rolled back."""
        async with self._factory() as session:
            yield session

    async def ping(self) -> None:
        from sqlalchemy import text

        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def dispose(self) -> None:
        await self.engine.dispose()
