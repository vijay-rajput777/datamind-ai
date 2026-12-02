"""Lazily-built heavy resources (embedding model, vector store, pipeline).

The API process never loads the embedding model unless it runs jobs inline, and neither the
model nor the vector-store connection is created until first use."""

from llama_index.core.base.embeddings.base import BaseEmbedding
from llama_index.core.vector_stores.types import BasePydanticVectorStore
from redis.asyncio import Redis

from app.core.config import Settings
from app.core.db import Database
from app.documents.indexing.embeddings import get_embed_model
from app.documents.indexing.vector_store import make_vector_store
from app.documents.pipeline import DocumentPipeline
from app.documents.storage import LocalStorage


class DocumentResources:
    def __init__(
        self,
        settings: Settings,
        embed_model: BaseEmbedding | None = None,
        vector_store: BasePydanticVectorStore | None = None,
    ) -> None:
        self.settings = settings
        self.storage = LocalStorage(settings.storage_dir)
        self._embed = embed_model
        self._vectors = vector_store

    @property
    def embed_model(self) -> BaseEmbedding:
        if self._embed is None:
            self._embed = get_embed_model(self.settings)
        return self._embed

    @property
    def vector_store(self) -> BasePydanticVectorStore:
        if self._vectors is None:
            self._vectors = make_vector_store(self.settings)
        return self._vectors

    def pipeline(self, db: Database, redis: Redis) -> DocumentPipeline:
        return DocumentPipeline(db, self.settings, self.storage, self, self, redis)  # type: ignore[arg-type]
