"""Document lifecycle: upload, status, delete, reindex and retention."""

import logging
import uuid
from datetime import UTC, datetime, timedelta

from redis.asyncio import Redis

from app.core.config import Settings
from app.core.db import Database
from app.core.errors import ConflictError, DataMindError, NotFoundError, RateLimitedError
from app.core.redis import FixedWindowLimiter
from app.documents.resources import DocumentResources
from app.documents.storage import LocalStorage
from app.documents.validation import validate_upload
from app.models import AuditLog, Document, DocumentStatus
from app.repositories.analyses import AnalysisRepository
from app.repositories.documents import DocumentRepository
from app.repositories.users import AuditRepository
from app.services.auth_service import Principal
from app.workers.queue import JobQueue

logger = logging.getLogger("datamind.documents")

BUSY = {s.value for s in DocumentStatus} - {DocumentStatus.READY.value, DocumentStatus.FAILED.value}


class DocumentDeletionError(DataMindError):
    code = "DELETION_FAILED"
    retryable = True


class DocumentService:
    def __init__(self, db: Database, redis: Redis, settings: Settings, resources: DocumentResources, queue: JobQueue) -> None:
        self.db, self.settings, self.resources, self.queue = db, settings, resources, queue
        self.storage: LocalStorage = resources.storage
        self.limiter = FixedWindowLimiter(redis)

    # --- upload -------------------------------------------------------------------

    async def upload(self, principal: Principal, filename: str | None, data: bytes, ip: str | None = None) -> Document:
        validated = validate_upload(filename, data, self.settings)

        res = await self.limiter.hit(f"upload:{principal.user_id}", self.settings.uploads_per_hour, 3600)
        if not res.allowed:
            raise RateLimitedError("Too many uploads, try again later", retry_after=res.retry_after)

        async with self.db.session() as s:
            repo = DocumentRepository(s)
            if await repo.count(principal.user_id) >= self.settings.max_documents_per_user:
                raise ConflictError("Document limit reached. Delete some documents first.", code="DOCUMENT_LIMIT")
            existing = await repo.by_hash(principal.user_id, validated.sha256)
            if existing is not None:
                raise ConflictError(
                    "You have already uploaded this file", code="DUPLICATE_DOCUMENT", documentId=str(existing.id)
                )

        doc_id = uuid.uuid4()
        key = self.storage.key_for(principal.user_id, doc_id)
        retention = self.settings.document_retention_days
        doc = Document(
            id=doc_id,
            owner_id=principal.user_id,
            filename=validated.filename,
            extension=validated.extension,
            content_type=validated.content_type,
            size_bytes=validated.size,
            sha256=validated.sha256,
            storage_key=key,
            status=DocumentStatus.UPLOADED.value,
            expires_at=datetime.now(UTC) + timedelta(days=retention) if retention else None,
        )
        await self.storage.save(key, data)
        try:
            async with self.db.session() as s:
                DocumentRepository(s).add(doc)
                AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="document.upload", resource=str(doc_id), ip=ip))
                await s.commit()
        except Exception:
            await self.storage.delete(key)  # do not strand an unreferenced file
            raise
        await self._enqueue(principal, doc_id)
        return doc

    async def _enqueue(self, principal: Principal, doc_id: uuid.UUID) -> None:
        try:
            await self.queue.enqueue_document(doc_id)
        except Exception:
            logger.exception("Could not enqueue document processing")
            async with self.db.session() as s:
                doc = await DocumentRepository(s).get_owned(principal.user_id, doc_id)
                if doc:
                    doc.status = DocumentStatus.FAILED.value
                    doc.error = "Processing could not be started. Use reindexDocument to retry."
                    await s.commit()

    # --- reads ----------------------------------------------------------------------

    async def get(self, principal: Principal, doc_id: uuid.UUID) -> Document:
        async with self.db.session() as s:
            doc = await DocumentRepository(s).get_owned(principal.user_id, doc_id)
        if doc is None:
            raise NotFoundError("Document not found")
        return doc

    async def list(self, principal: Principal, status: str | None, offset: int, limit: int) -> tuple[list[Document], int]:
        async with self.db.session() as s:
            repo = DocumentRepository(s)
            return await repo.list_owned(principal.user_id, status, offset, limit), await repo.count(principal.user_id, status)

    # --- delete / reindex -----------------------------------------------------------------

    async def _purge(self, doc: Document) -> None:
        """Remove vectors and the stored file. Raises if either fails so the row (our record
        that data still exists) is kept and the deletion can be retried."""
        try:
            await self.resources.pipeline(self.db, self.limiter._redis).delete_vectors(doc.id)
            await self.storage.delete(doc.storage_key)
        except Exception:
            logger.exception("Document purge failed", extra={"extra_fields": {"document_id": str(doc.id)}})
            raise DocumentDeletionError("The document could not be fully deleted. Please try again.") from None

    async def delete(self, principal: Principal, doc_id: uuid.UUID, ip: str | None = None) -> bool:
        async with self.db.session() as s:
            doc = await DocumentRepository(s).get_owned(principal.user_id, doc_id)
        if doc is None:
            raise NotFoundError("Document not found")
        await self._purge(doc)
        async with self.db.session() as s:
            row = await DocumentRepository(s).get_owned(principal.user_id, doc_id)
            if row is not None:
                await s.delete(row)
            await AnalysisRepository(s).scrub_document(principal.user_id, str(doc_id))  # no quoted text outlives the document
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="document.delete", resource=str(doc_id), ip=ip))
            await s.commit()
        # A job that was mid-flight notices the missing row and removes its own vectors.
        return True

    async def reindex(self, principal: Principal, doc_id: uuid.UUID, ip: str | None = None) -> Document:
        async with self.db.session() as s:
            doc = await DocumentRepository(s).get_owned(principal.user_id, doc_id)
            if doc is None:
                raise NotFoundError("Document not found")
            if doc.status in BUSY:
                raise ConflictError("The document is still being processed", code="DOCUMENT_BUSY")
            doc.status = DocumentStatus.UPLOADED.value
            doc.error = None
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="document.reindex", resource=str(doc_id), ip=ip))
            await s.commit()
        await self._enqueue(principal, doc_id)
        return await self.get(principal, doc_id)

    # --- retention --------------------------------------------------------------------------

    async def purge_expired(self) -> int:
        """Delete documents past their retention date. Returns how many were removed."""
        removed = 0
        async with self.db.session() as s:
            expired = await DocumentRepository(s).expired(datetime.now(UTC))
        for doc in expired:
            try:
                await self._purge(doc)
            except DocumentDeletionError:
                continue  # retried on the next run
            async with self.db.session() as s:
                row = await s.get(Document, doc.id)
                if row is not None:
                    await s.delete(row)
                AuditRepository(s).add(AuditLog(user_id=doc.owner_id, action="document.expire", resource=str(doc.id)))
                await s.commit()
            removed += 1
        return removed
