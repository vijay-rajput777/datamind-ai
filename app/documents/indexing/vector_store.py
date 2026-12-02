"""Vector store construction. pgvector in production; an in-memory LlamaIndex store for tests."""

from llama_index.core.vector_stores import FilterOperator, MetadataFilter, MetadataFilters
from llama_index.core.vector_stores.types import BasePydanticVectorStore
from sqlalchemy.engine import make_url

from llama_index.core.schema import TextNode
from llama_index.core.vector_stores import SimpleVectorStore
from llama_index.core.vector_stores.types import VectorStoreQueryResult
from pydantic import PrivateAttr

from app.core.config import Settings


class MemoryVectorStore(SimpleVectorStore):
    """In-memory store (tests / quick local runs). LlamaIndex's SimpleVectorStore keeps no text, so
    this keeps it alongside the vectors and returns full nodes like the pgvector store does."""

    _texts: dict = PrivateAttr(default_factory=dict)

    async def async_add(self, nodes, **kw):
        for n in nodes:
            self._texts[n.node_id] = n.get_content()
        return await super().async_add(nodes, **kw)

    async def aquery(self, query, **kw):
        res = await super().aquery(query, **kw)
        nodes = [TextNode(id_=i, text=self._texts.get(i, ""), metadata=dict(self.data.metadata_dict.get(i, {}))) for i in res.ids]
        return VectorStoreQueryResult(nodes=nodes, similarities=res.similarities, ids=res.ids)


def make_vector_store(settings: Settings) -> BasePydanticVectorStore:
    if settings.vector_backend == "memory":
        return MemoryVectorStore()

    from llama_index.vector_stores.postgres import PGVectorStore

    url = make_url(settings.database_url)
    if not url.drivername.startswith("postgresql"):
        raise ValueError("vector_backend=pgvector requires a PostgreSQL DATABASE_URL")
    return PGVectorStore.from_params(
        host=url.host,
        port=url.port or 5432,
        database=url.database,
        user=url.username,
        password=url.password,
        table_name=settings.vector_table_name,  # LlamaIndex stores it as data_<name>
        embed_dim=settings.embedding_dim,
        use_jsonb=True,
        indexed_metadata_keys={("owner_id", "text"), ("file_id", "text")},  # fast ACL / per-document filters
        hybrid_search=True,  # vector + full-text, used by the Phase 6 retriever
        text_search_config="english",
        hnsw_kwargs={"hnsw_m": 16, "hnsw_ef_construction": 64, "hnsw_ef_search": 40, "hnsw_dist_method": "vector_cosine_ops"},
    )


# NOTE: not "document_id" - LlamaIndex reserves that key and overwrites it with the ref doc id.
def document_filter(document_id: str) -> MetadataFilters:
    return MetadataFilters(filters=[MetadataFilter(key="file_id", value=document_id, operator=FilterOperator.EQ)])
