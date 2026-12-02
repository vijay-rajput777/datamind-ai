import uuid
from collections.abc import Sequence

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Analysis, DbConnection, SchemaSnapshot


class ConnectionRepository:
    """Every lookup is scoped by owner_id: another user's connection is indistinguishable from a missing one."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    def add(self, conn: DbConnection) -> None:
        self.s.add(conn)

    async def get_owned(self, owner_id: uuid.UUID, conn_id: uuid.UUID) -> DbConnection | None:
        return await self.s.scalar(
            select(DbConnection).where(DbConnection.id == conn_id, DbConnection.owner_id == owner_id)
        )

    async def name_exists(self, owner_id: uuid.UUID, name: str) -> bool:
        return (
            await self.s.scalar(
                select(func.count()).select_from(DbConnection).where(DbConnection.owner_id == owner_id, DbConnection.name == name)
            )
        ) > 0

    async def count(self, owner_id: uuid.UUID) -> int:
        return await self.s.scalar(select(func.count()).select_from(DbConnection).where(DbConnection.owner_id == owner_id)) or 0

    async def list_owned(self, owner_id: uuid.UUID, offset: int, limit: int) -> list[DbConnection]:
        rows = await self.s.scalars(
            select(DbConnection)
            .where(DbConnection.owner_id == owner_id)
            .order_by(DbConnection.created_at.desc(), DbConnection.id)
            .offset(offset)
            .limit(limit)
        )
        return list(rows)

    async def delete(self, conn: DbConnection) -> None:
        await self.s.execute(delete(Analysis).where(Analysis.connection_id == conn.id))
        await self.s.execute(delete(SchemaSnapshot).where(SchemaSnapshot.connection_id == conn.id))
        await self.s.delete(conn)

    # --- snapshots ---

    async def get_snapshot(self, conn_id: uuid.UUID) -> SchemaSnapshot | None:
        return await self.s.scalar(select(SchemaSnapshot).where(SchemaSnapshot.connection_id == conn_id))

    async def get_snapshots(self, conn_ids: Sequence[uuid.UUID]) -> list[SchemaSnapshot]:
        return list(await self.s.scalars(select(SchemaSnapshot).where(SchemaSnapshot.connection_id.in_(conn_ids))))

    async def save_snapshot(self, conn_id: uuid.UUID, metadata: dict) -> SchemaSnapshot:
        snap = await self.get_snapshot(conn_id)
        if snap is None:
            snap = SchemaSnapshot(connection_id=conn_id, version=1, metadata_json=metadata)
            self.s.add(snap)
        else:
            snap.version += 1
            snap.metadata_json = metadata
            snap.ai_description = None  # stale until regenerated
            snap.table_descriptions = None
            snap.description_status = "NONE"
            snap.description_model = None
            snap.described_at = None
        return snap
