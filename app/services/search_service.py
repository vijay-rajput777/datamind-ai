"""Direct semantic search over a user's documents (no LLM involved)."""

import uuid

from redis.asyncio import Redis

from app.core.config import Settings
from app.core.db import Database
from app.core.errors import ConflictError, NotFoundError, RateLimitedError, ValidationFailedError
from app.core.redis import FixedWindowLimiter
from app.documents.resources import DocumentResources
from app.models import DocumentStatus
from app.rag.retriever import Passage, Retriever
from app.repositories.documents import DocumentRepository
from app.services.auth_service import Principal


class DocumentSearchService:
    def __init__(self, db: Database, redis: Redis, settings: Settings, resources: DocumentResources) -> None:
        self.db, self.settings = db, settings
        self.retriever = Retriever(resources, settings)
        self.limiter = FixedWindowLimiter(redis)

    async def search(self, principal: Principal, query: str, document_ids: list[uuid.UUID] | None, top_k: int) -> list[Passage]:
        query = query.strip()
        if not query or len(query) > self.settings.max_question_chars:
            raise ValidationFailedError(f"`query` must be 1-{self.settings.max_question_chars} characters", field="query")
        res = await self.limiter.hit(f"docsearch:{principal.user_id}", self.settings.document_searches_per_hour, 3600)
        if not res.allowed:
            raise RateLimitedError("Too many searches, try again later", retry_after=res.retry_after)
        limit = self.settings.rag_max_documents
        async with self.db.session() as s:
            repo = DocumentRepository(s)
            if document_ids:
                ids = list(dict.fromkeys(document_ids))[: limit + 1]
                if len(ids) > limit:
                    raise ValidationFailedError(f"At most {limit} documents can be searched at once", field="documentIds")
                docs = await repo.get_many_owned(principal.user_id, ids)
                if len(docs) != len(ids):
                    raise NotFoundError("Document not found")
                if any(d.status != DocumentStatus.READY.value for d in docs):
                    raise ConflictError("A selected document is not ready yet", code="DOCUMENT_NOT_READY")
            else:
                docs = await repo.list_owned(principal.user_id, DocumentStatus.READY.value, 0, limit)
        return await self.retriever.search(principal.user_id, query, [str(d.id) for d in docs], top_k)
