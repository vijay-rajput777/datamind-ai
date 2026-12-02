"""Local embedding model (sentence-transformers) exposed as a LlamaIndex embedding. Groq has no
embeddings API, so vectors are computed in-process and no document text leaves the server."""

import asyncio
from functools import lru_cache
from typing import Any

from llama_index.core.base.embeddings.base import BaseEmbedding
from pydantic import PrivateAttr

from app.core.config import Settings


class SentenceTransformerEmbedding(BaseEmbedding):
    _model: Any = PrivateAttr()

    def __init__(self, model_name: str, batch_size: int = 32, **kw) -> None:
        from sentence_transformers import SentenceTransformer

        super().__init__(model_name=model_name, embed_batch_size=batch_size, **kw)
        self._model = SentenceTransformer(model_name, device="cpu")

    @property
    def dimension(self) -> int:
        return int(self._model.get_sentence_embedding_dimension())

    def _encode(self, texts: list[str]) -> list[list[float]]:
        return self._model.encode(
            texts, batch_size=self.embed_batch_size, normalize_embeddings=True, show_progress_bar=False
        ).tolist()

    # BaseEmbedding contract: sync primitives plus async wrappers that keep the event loop free.
    def _get_query_embedding(self, query: str) -> list[float]:
        return self._encode([query])[0]

    def _get_text_embedding(self, text: str) -> list[float]:
        return self._encode([text])[0]

    def _get_text_embeddings(self, texts: list[str]) -> list[list[float]]:
        return self._encode(texts)

    async def _aget_query_embedding(self, query: str) -> list[float]:
        return (await asyncio.to_thread(self._encode, [query]))[0]

    async def _aget_text_embedding(self, text: str) -> list[float]:
        return (await asyncio.to_thread(self._encode, [text]))[0]

    async def _aget_text_embeddings(self, texts: list[str]) -> list[list[float]]:
        return await asyncio.to_thread(self._encode, texts)


@lru_cache(maxsize=2)
def _load(model_name: str, batch: int) -> SentenceTransformerEmbedding:
    return SentenceTransformerEmbedding(model_name, batch)  # loaded once per process (downloads on first use)


def get_embed_model(settings: Settings) -> BaseEmbedding:
    model = _load(settings.embedding_model, settings.embedding_batch_size)
    if model.dimension != settings.embedding_dim:
        raise ValueError(
            f"EMBEDDING_DIM={settings.embedding_dim} but {settings.embedding_model} produces {model.dimension}-dim vectors"
        )
    return model
