"""Semantic + keyword retrieval over a user's own document chunks (LlamaIndex vector store).

Access control is enforced twice: the vector query is filtered by ``owner_id`` (and by the allowed
document ids), and every returned node is re-checked in Python, so a store or filter bug cannot leak
another user's text.
"""

import logging
import uuid
from dataclasses import dataclass

from llama_index.core.vector_stores import FilterOperator, MetadataFilter, MetadataFilters
from llama_index.core.vector_stores.types import VectorStoreQuery, VectorStoreQueryMode

from app.core.config import Settings
from app.documents.resources import DocumentResources

log = logging.getLogger("datamind.rag")


@dataclass(frozen=True)
class Passage:
    document_id: str
    filename: str
    page: int | None
    chunk_index: int | None
    text: str
    score: float | None


class Retriever:
    def __init__(self, resources: DocumentResources, settings: Settings) -> None:
        self._res, self._s = resources, settings

    async def search(self, owner_id: uuid.UUID, query: str, document_ids: list[str], top_k: int | None = None) -> list[Passage]:
        """Passages from `document_ids` (which the caller has already verified are the owner's).

        An empty `document_ids` returns nothing: there is no "search everything" mode here, so a
        forgotten scope can never widen into other documents.
        """
        if not document_ids or not query.strip():
            return []
        s = self._s
        top_k = min(top_k or s.rag_top_k, s.rag_max_top_k)
        owner = str(owner_id)
        allowed = set(document_ids)
        filters = MetadataFilters(
            filters=[
                MetadataFilter(key="owner_id", value=owner, operator=FilterOperator.EQ),
                MetadataFilter(key="file_id", value=list(allowed), operator=FilterOperator.IN),
            ]
        )
        embedding = await self._res.embed_model.aget_query_embedding(query)
        mode = VectorStoreQueryMode.HYBRID if s.vector_backend == "pgvector" else VectorStoreQueryMode.DEFAULT
        result = await self._res.vector_store.aquery(
            VectorStoreQuery(
                query_embedding=embedding, query_str=query, similarity_top_k=top_k * s.rag_fetch_multiplier, filters=filters, mode=mode
            )
        )
        scores = list(result.similarities or [])
        seen: set[tuple[str, int | None, str]] = set()
        passages: list[Passage] = []
        for i, node in enumerate(result.nodes or []):
            meta = node.metadata or {}
            if meta.get("owner_id") != owner or meta.get("file_id") not in allowed:
                log.warning("vector store returned a node outside the caller's scope; dropped")
                continue
            text = node.get_content().strip()
            key = (meta["file_id"], meta.get("chunk_index"), text[:80])
            if not text or key in seen:
                continue
            seen.add(key)
            passages.append(
                Passage(
                    document_id=meta["file_id"],
                    filename=str(meta.get("filename") or "document"),
                    page=meta.get("page"),
                    chunk_index=meta.get("chunk_index"),
                    text=text[: s.rag_passage_chars],
                    score=float(scores[i]) if i < len(scores) and scores[i] is not None else None,
                )
            )
        passages.sort(key=lambda p: (p.score is None, -(p.score or 0.0)))
        return passages[:top_k]
