"""Upload -> validate -> extract -> clean -> chunk -> embed -> index -> READY.

Runs inside a worker (or inline in tests). Every stage persists its status and publishes an
event. Any failure ends in FAILED with a coarse message; details go to the server log only.
Running it again for the same document is safe (previous vectors are removed first).
"""

import asyncio
import logging
from datetime import UTC, datetime
from typing import Protocol

from llama_index.core.base.embeddings.base import BaseEmbedding
from llama_index.core.vector_stores.types import BasePydanticVectorStore
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.db import Database
from app.core.errors import DataMindError
from app.core.events import document_channel, publish
from app.documents.chunking.splitter import chunk_documents
from app.documents.indexing.vector_store import document_filter
from app.documents.loaders.base import ExtractionError
from app.documents.loaders.formats import extract
from app.documents.processors.cleaning import clean_extraction
from app.documents.storage import LocalStorage, StorageError
from app.documents.validation import validate_upload
from app.models import Document, DocumentStatus

logger = logging.getLogger("datamind.documents")


class HasEmbedModel(Protocol):
    embed_model: BaseEmbedding


class HasVectorStore(Protocol):
    vector_store: BasePydanticVectorStore

NO_TEXT = "No extractable text was found. Scanned documents (images) are not supported."
GENERIC_FAILURE = "Processing failed. Please try again or re-upload the file."


class DocumentPipeline:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        storage: LocalStorage,
        embeddings: "HasEmbedModel",
        vectors: "HasVectorStore",
        redis: Redis,
    ) -> None:
        self.db, self.settings, self.storage, self.redis = db, settings, storage, redis
        self._embeddings, self._vectors = embeddings, vectors

    @property
    def embed_model(self) -> BaseEmbedding:
        return self._embeddings.embed_model  # resolved on first use

    @property
    def vector_store(self) -> BasePydanticVectorStore:
        return self._vectors.vector_store

    # --- vector helpers -----------------------------------------------------

    async def delete_vectors(self, document_id) -> None:
        await self.vector_store.adelete_nodes(filters=document_filter(str(document_id)))

    # --- status ---------------------------------------------------------------

    async def _set(self, document_id, status: DocumentStatus, **fields) -> bool:
        """Persist a stage change. Returns False if the document no longer exists."""
        async with self.db.session() as s:
            doc = await s.get(Document, document_id)
            if doc is None:
                return False
            doc.status = status.value
            for k, v in fields.items():
                setattr(doc, k, v)
            await s.commit()
            payload = {
                "documentId": str(doc.id), "ownerId": str(doc.owner_id), "status": doc.status,
                "error": doc.error, "chunkCount": doc.chunk_count,
            }
        await publish(self.redis, document_channel(document_id), payload)
        return True

    # --- main entry ---------------------------------------------------------------

    async def run(self, document_id) -> None:
        async with self.db.session() as s:
            doc = await s.get(Document, document_id)
            if doc is None:
                return
            owner_id, filename, ext, key = str(doc.owner_id), doc.filename, doc.extension, doc.storage_key
            doc_id = str(doc.id)

        try:
            await self._process(document_id, doc_id, owner_id, filename, ext, key)
        except asyncio.CancelledError:
            raise
        except (ExtractionError, DataMindError) as err:
            message = getattr(err, "public_message", None) or err.message
            await self._fail(document_id, message)
        except StorageError:
            await self._fail(document_id, "The stored file could not be read.")
        except Exception:
            logger.exception("Document processing failed", extra={"extra_fields": {"document_id": doc_id}})
            await self._fail(document_id, GENERIC_FAILURE)

    async def _fail(self, document_id, message: str) -> None:
        try:
            await self.delete_vectors(document_id)  # never leave a half-indexed document searchable
        except Exception:
            logger.exception("Could not clean up vectors after failure")
        await self._set(document_id, DocumentStatus.FAILED, error=message[:255], chunk_count=0)

    async def _process(self, document_id, doc_id: str, owner_id: str, filename: str, ext: str, key: str) -> None:
        s = self.settings
        if not await self._set(document_id, DocumentStatus.VALIDATING, error=None):
            return
        data = await self.storage.read(key)
        validate_upload(filename, data, s)  # re-check what is on disk, not just what was uploaded

        await self._set(document_id, DocumentStatus.EXTRACTING)
        try:
            extraction = await asyncio.wait_for(
                asyncio.to_thread(extract, ext, data, s), timeout=s.extraction_timeout_seconds
            )
        except TimeoutError:
            raise ExtractionError("Extracting the text took too long") from None
        extraction = clean_extraction(extraction)
        if not extraction.sections:
            raise ExtractionError(NO_TEXT)

        await self._set(document_id, DocumentStatus.CHUNKING, char_count=extraction.char_count, page_count=extraction.page_count)
        documents = extraction.to_documents(
            {"owner_id": owner_id, "file_id": doc_id, "filename": filename}, doc_id
        )
        nodes = await asyncio.to_thread(chunk_documents, documents, s)
        if not nodes:
            raise ExtractionError(NO_TEXT)
        for i, node in enumerate(nodes):
            node.metadata["chunk_index"] = i

        await self._set(document_id, DocumentStatus.EMBEDDING)
        await self.delete_vectors(document_id)  # idempotent re-runs / reindex
        batch = s.embedding_batch_size * 4
        for start in range(0, len(nodes), batch):
            window = nodes[start : start + batch]
            embeddings = await self.embed_model.aget_text_embedding_batch(
                [n.get_content(metadata_mode="embed") for n in window]
            )
            for node, emb in zip(window, embeddings):
                node.embedding = emb

        if not await self._set(document_id, DocumentStatus.INDEXING):
            return
        await self.vector_store.async_add(nodes)

        # The user may have deleted the document while we worked: do not leave orphan vectors.
        ok = await self._set(
            document_id, DocumentStatus.READY, chunk_count=len(nodes), error=None, processed_at=datetime.now(UTC)
        )
        if not ok:
            await self.delete_vectors(document_id)
