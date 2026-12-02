import uuid
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import Document


class DocumentRepository:
    """Owner-scoped: someone else's document is indistinguishable from a missing one."""

    def __init__(self, session: AsyncSession) -> None:
        self.s = session

    def add(self, doc: Document) -> None:
        self.s.add(doc)

    async def get_owned(self, owner_id: uuid.UUID, doc_id: uuid.UUID) -> Document | None:
        return await self.s.scalar(select(Document).where(Document.id == doc_id, Document.owner_id == owner_id))

    async def get_many_owned(self, owner_id: uuid.UUID, ids: list[uuid.UUID]) -> list[Document]:
        rows = await self.s.scalars(select(Document).where(Document.owner_id == owner_id, Document.id.in_(ids)))
        return list(rows)

    async def by_hash(self, owner_id: uuid.UUID, sha256: str) -> Document | None:
        return await self.s.scalar(select(Document).where(Document.owner_id == owner_id, Document.sha256 == sha256))

    async def count(self, owner_id: uuid.UUID, status: str | None = None) -> int:
        q = select(func.count()).select_from(Document).where(Document.owner_id == owner_id)
        if status:
            q = q.where(Document.status == status)
        return await self.s.scalar(q) or 0

    async def list_owned(self, owner_id: uuid.UUID, status: str | None, offset: int, limit: int) -> list[Document]:
        q = select(Document).where(Document.owner_id == owner_id)
        if status:
            q = q.where(Document.status == status)
        rows = await self.s.scalars(q.order_by(Document.created_at.desc(), Document.id).offset(offset).limit(limit))
        return list(rows)

    async def expired(self, now: datetime, limit: int = 200) -> list[Document]:
        rows = await self.s.scalars(
            select(Document).where(Document.expires_at.is_not(None), Document.expires_at < now).limit(limit)
        )
        return list(rows)
