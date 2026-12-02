"""Document pipeline against real pgvector, the real embedding model, and real Redis/ARQ.

    docker compose -f docker-compose.test.yml up -d --wait
    $env:DATAMIND_REAL_DB_TESTS = "1"; pytest tests/integration/test_real_documents.py
"""

import os
import uuid

import fakeredis.aioredis
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from llama_index.core.vector_stores import MetadataFilter, MetadataFilters
from llama_index.core.vector_stores.types import VectorStoreQuery, VectorStoreQueryMode
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db import Database
from app.documents.indexing.embeddings import get_embed_model
from app.documents.indexing.vector_store import make_vector_store
from app.main import create_app
from app.models import Base, User
from tests.conftest import make_settings, register_user
from tests.doc_helpers import REFUND_TEXT, SHIPPING_TEXT, HashingEmbedding, HookedStore, make_docx, make_pdf
from tests.integration.test_documents import DELETE, REINDEX, Harness

pytestmark = pytest.mark.skipif(
    not os.getenv("DATAMIND_REAL_DB_TESTS"), reason="set DATAMIND_REAL_DB_TESTS=1 with docker-compose.test.yml up"
)

VEC_URL = "postgresql+asyncpg://vec:vec_pw@127.0.0.1:55433/vec"


@pytest_asyncio.fixture
async def real(tmp_path):
    """App DB is SQLite, but vectors live in real pgvector and are embedded by the real model."""
    pg_settings = make_settings(database_url=VEC_URL, vector_backend="pgvector", vector_table_name=f"t{uuid.uuid4().hex[:8]}")
    store = make_vector_store(pg_settings)
    settings = make_settings(storage_dir=str(tmp_path / "files"), vector_backend="pgvector")
    app = create_app(
        settings, redis=fakeredis.aioredis.FakeRedis(decode_responses=True),
        embed_model=get_embed_model(settings), vector_store=store,
    )
    table = f"data_{pg_settings.vector_table_name}"
    async with app.router.lifespan_context(app):
        async with app.state.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            h = Harness(app, c)
            h.table = table
            yield h
    eng = create_async_engine(VEC_URL)
    async with eng.begin() as conn:
        await conn.execute(text(f'DROP TABLE IF EXISTS "{table}"'))
    await eng.dispose()


async def pg_rows(table: str, where: str = "true") -> list:
    eng = create_async_engine(VEC_URL)
    try:
        async with eng.connect() as conn:
            return (await conn.execute(text(f'SELECT metadata_, text FROM "{table}" WHERE {where}'))).fetchall()
    finally:
        await eng.dispose()


async def test_real_model_pgvector_semantic_and_hybrid_search(real):
    token = await register_user(real.gql, "alice@example.com")
    owner = (await real.gql("{ me { id } }", token=token))["data"]["me"]["id"]
    refund = await real.upload_ok(token, "policy.pdf", make_pdf([REFUND_TEXT, SHIPPING_TEXT]))
    other = await real.upload_ok(token, "faq.docx", make_docx(["Our offices are in Berlin and Lisbon. Support is open weekdays."]))
    assert (await real.status(token, refund["id"]))["status"] == "READY"
    assert (await real.status(token, other["id"]))["status"] == "READY"

    rows = await pg_rows(real.table)
    assert len(rows) >= 3
    meta = rows[0][0]
    assert meta["owner_id"] == owner and meta["file_id"] in (refund["id"], other["id"]) and meta["filename"]

    store, embed = real.app.state.documents.vector_store, real.app.state.documents.embed_model
    flt = MetadataFilters(filters=[MetadataFilter(key="owner_id", value=owner)])

    async def top(q, mode=VectorStoreQueryMode.DEFAULT):
        res = await store.aquery(
            VectorStoreQuery(
                query_embedding=await embed.aget_query_embedding(q), query_str=q, similarity_top_k=1, filters=flt, mode=mode
            )
        )
        return res.nodes[0]

    # semantic: the question shares no keywords with the answer text
    node = await top("Can I get my money back for something I bought?")
    assert "refund" in node.get_content().lower() and node.metadata["page"] == 1
    node = await top("when will my parcel arrive")
    assert "delivery" in node.get_content().lower()
    # hybrid (vector + full-text)
    node = await top("Berlin Lisbon offices", VectorStoreQueryMode.HYBRID)
    assert "Berlin" in node.get_content()

    # access control by filter: another owner sees nothing
    nobody = MetadataFilters(filters=[MetadataFilter(key="owner_id", value=str(uuid.uuid4()))])
    res = await store.aquery(
        VectorStoreQuery(query_embedding=await embed.aget_query_embedding("refund"), similarity_top_k=5, filters=nobody)
    )
    assert not res.nodes


async def test_real_delete_and_reindex_in_pgvector(real):
    token = await register_user(real.gql, "bob@example.com")
    doc = await real.upload_ok(token, "a.pdf", make_pdf([REFUND_TEXT, SHIPPING_TEXT]))
    keep = await real.upload_ok(token, "b.txt", b"Completely different content about gardening and tomato plants.")
    before = await pg_rows(real.table, f"metadata_->>'file_id' = '{doc['id']}'")
    assert len(before) >= 2

    assert "errors" not in await real.gql(REINDEX, {"id": doc["id"]}, token=token)
    await real.app.state.queue.drain()
    assert len(await pg_rows(real.table, f"metadata_->>'file_id' = '{doc['id']}'")) == len(before)  # no duplicates

    assert (await real.gql(DELETE, {"id": doc["id"]}, token=token))["data"]["deleteDocument"] is True
    assert await pg_rows(real.table, f"metadata_->>'file_id' = '{doc['id']}'") == []
    assert len(await pg_rows(real.table, f"metadata_->>'file_id' = '{keep['id']}'")) >= 1  # other file untouched


async def test_arq_worker_processes_jobs_from_real_redis(tmp_path):
    """upload -> ArqQueue -> real Redis -> arq Worker -> pipeline -> READY."""
    from arq.connections import RedisSettings
    from arq.worker import Worker, func
    from redis.asyncio import Redis

    from app.documents.resources import DocumentResources
    from app.services.auth_service import Principal
    from app.services.document_service import DocumentService
    from app.workers.queue import ArqQueue

    redis_url = "redis://127.0.0.1:56379/0"
    settings = make_settings(storage_dir=str(tmp_path / "files"), redis_url=redis_url, queue_backend="arq", vector_backend="memory")
    db = Database(settings)
    async with db.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    user = User(email="w@example.com", password_hash="x")
    async with db.session() as s:
        s.add(user)
        await s.commit()
    redis = Redis.from_url(redis_url, decode_responses=True)
    await redis.flushdb()

    store = HookedStore()
    resources = DocumentResources(settings, HashingEmbedding(), store)
    pipeline = resources.pipeline(db, redis)
    queue = ArqQueue(settings)
    service = DocumentService(db, redis, settings, resources, queue)
    principal = Principal(user.id, user.email, "jwt")

    try:
        doc = await service.upload(principal, "a.txt", REFUND_TEXT.encode())
        assert doc.status == "UPLOADED"  # API returned before any processing happened

        async def process_document(ctx, document_id: str):
            await pipeline.run(uuid.UUID(document_id))

        worker = Worker(
            functions=[func(process_document, name="process_document")],
            redis_settings=RedisSettings.from_dsn(redis_url),
            burst=True, max_tries=1, handle_signals=False,
        )
        await worker.main()
        await worker.pool.close(close_connection_pool=True)  # Worker.close() uses SIGUSR1, absent on Windows

        done = await service.get(principal, doc.id)
        assert done.status == "READY" and done.chunk_count >= 1
        assert len([m for m in store.data.metadata_dict.values() if m["file_id"] == str(doc.id)]) == done.chunk_count
    finally:
        await queue.close()
        await redis.aclose()
        await db.dispose()
