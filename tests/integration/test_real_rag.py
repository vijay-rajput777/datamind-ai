"""RAG against real pgvector (hybrid search + filters) with the real embedding model.
See test_real_documents.py for how to start the services."""

import os
import uuid

import fakeredis.aioredis
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from app.documents.indexing.embeddings import get_embed_model
from app.documents.indexing.vector_store import make_vector_store
from app.main import create_app
from app.models import Base
from tests.conftest import groq_settings, make_settings, register_user
from tests.doc_helpers import REFUND_TEXT, SHIPPING_TEXT, make_docx, make_pdf
from tests.integration.test_documents import Harness
from tests.integration.test_rag import ASK, GET_RAG, SEARCH, Brain, code

pytestmark = pytest.mark.skipif(
    not os.getenv("DATAMIND_REAL_DB_TESTS"), reason="set DATAMIND_REAL_DB_TESTS=1 with docker-compose.test.yml up"
)
VEC_URL = "postgresql+asyncpg://vec:vec_pw@127.0.0.1:55433/vec"


@pytest_asyncio.fixture
async def real(tmp_path, fake_groq):
    pg = make_settings(database_url=VEC_URL, vector_backend="pgvector", vector_table_name=f"t{uuid.uuid4().hex[:8]}")
    store = make_vector_store(pg)
    settings = groq_settings(fake_groq, storage_dir=str(tmp_path / "files"), vector_backend="pgvector", schema_descriptions_enabled=False)
    app = create_app(settings, redis=fakeredis.aioredis.FakeRedis(decode_responses=True), embed_model=get_embed_model(settings), vector_store=store)
    table = f"data_{pg.vector_table_name}"
    async with app.router.lifespan_context(app):
        async with app.state.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            h = Harness(app, c)
            h.fake = fake_groq
            h.alice = await register_user(h.gql, "alice@example.com")
            h.bob = await register_user(h.gql, "bob@example.com")
            yield h
    eng = create_async_engine(VEC_URL)
    async with eng.begin() as conn:
        await conn.execute(text(f'DROP TABLE IF EXISTS "{table}"'))
    await eng.dispose()


async def test_real_semantic_hybrid_search_and_isolation(real):
    refund = (await real.upload_ok(real.alice, "policy.pdf", make_pdf([REFUND_TEXT, SHIPPING_TEXT])))["id"]
    offices = (await real.upload_ok(real.alice, "faq.docx", make_docx(["Our offices are in Berlin and Lisbon. Support is open weekdays."])))["id"]
    secret = (await real.upload_ok(real.bob, "bob.docx", make_docx(["Bob's private note: the refund vault code is 4417."])))["id"]

    # semantic: no shared keywords with the answer
    hits = (await real.gql(SEARCH, {"q": "Can I get my money back for something I bought?", "f": 3}, token=real.alice))["data"]["searchDocuments"]
    assert hits[0]["documentId"] == refund and "refund" in hits[0]["text"].lower() and hits[0]["page"] == 1
    hits = (await real.gql(SEARCH, {"q": "Berlin Lisbon offices", "f": 3}, token=real.alice))["data"]["searchDocuments"]
    assert hits[0]["documentId"] == offices

    # isolation: Bob's text never surfaces for Alice, even for a query that matches it best
    hits = (await real.gql(SEARCH, {"q": "refund vault code 4417", "f": 10}, token=real.alice))["data"]["searchDocuments"]
    assert hits and secret not in {h["documentId"] for h in hits} and "4417" not in str(hits)
    assert code(await real.gql(SEARCH, {"q": "refund", "d": [secret]}, token=real.alice)) == "NOT_FOUND"
    # scoping to one document restricts results to it
    scoped = (await real.gql(SEARCH, {"q": "refund", "d": [offices], "f": 5}, token=real.alice))["data"]["searchDocuments"]
    assert {h["documentId"] for h in scoped} == {offices}


async def test_real_end_to_end_cited_answer(real):
    refund = (await real.upload_ok(real.alice, "policy.pdf", make_pdf([REFUND_TEXT, SHIPPING_TEXT])))["id"]
    brain = Brain(cites=[1], answer="Within 30 days for a full refund.")
    real.fake.responder = brain
    resp = await real.gql(ASK, {"i": {"question": "How long do I have to return something?", "documentIds": [refund]}}, token=real.alice)
    await real.app.state.queue.drain()
    a = (await real.gql(GET_RAG, {"id": resp["data"]["askDataMind"]["id"]}, token=real.alice))["data"]["analysis"]
    assert a["status"] == "COMPLETED" and a["citations"][0]["documentId"] == refund
    assert "30 days" in a["citations"][0]["snippet"] or "refund" in a["citations"][0]["snippet"].lower()
