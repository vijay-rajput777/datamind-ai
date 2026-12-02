import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Analysis, AnalysisStatus


class AnalysisRepository:
    """Owner-scoped: someone else's analysis is indistinguishable from a missing one."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    def add(self, a: Analysis) -> None:
        self.s.add(a)

    async def get_owned(self, owner_id: uuid.UUID, analysis_id: uuid.UUID) -> Analysis | None:
        return await self.s.scalar(select(Analysis).where(Analysis.id == analysis_id, Analysis.owner_id == owner_id))

    async def get(self, analysis_id: uuid.UUID) -> Analysis | None:  # worker use only
        return await self.s.get(Analysis, analysis_id)

    async def active_count(self, owner_id: uuid.UUID) -> int:
        active = (AnalysisStatus.PENDING.value, AnalysisStatus.RUNNING.value)
        return await self.s.scalar(select(func.count()).select_from(Analysis).where(Analysis.owner_id == owner_id, Analysis.status.in_(active))) or 0

    async def scrub_document(self, owner_id: uuid.UUID, document_id: str) -> int:
        """Remove a deleted document's text (citation snippets) and id from the owner's history."""
        rows = await self.s.scalars(
            select(Analysis).where(Analysis.owner_id == owner_id, Analysis.document_ids.is_not(None)).order_by(Analysis.created_at.desc()).limit(5000)
        )
        touched = 0
        for a in rows:
            if document_id not in (a.document_ids or []):
                continue
            a.document_ids = [d for d in a.document_ids if d != document_id]
            a.citations = [c for c in (a.citations or []) if c.get("documentId") != document_id] or None
            touched += 1
        return touched

    def _filtered(self, owner_id: uuid.UUID, connection_id: uuid.UUID | None):
        q = select(Analysis).where(Analysis.owner_id == owner_id)
        return q.where(Analysis.connection_id == connection_id) if connection_id else q

    async def count(self, owner_id: uuid.UUID, connection_id: uuid.UUID | None) -> int:
        sub = self._filtered(owner_id, connection_id).subquery()
        return await self.s.scalar(select(func.count()).select_from(sub)) or 0

    async def list_owned(self, owner_id: uuid.UUID, connection_id: uuid.UUID | None, offset: int, limit: int) -> list[Analysis]:
        q = self._filtered(owner_id, connection_id).order_by(Analysis.created_at.desc(), Analysis.id).offset(offset).limit(limit)
        return list(await self.s.scalars(q))
