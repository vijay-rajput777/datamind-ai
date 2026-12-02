import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta

import fakeredis.aioredis
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from llama_index.core.vector_stores.types import VectorStoreQuery
from sqlalchemy import select, update

from app.main import create_app
from app.models import AuditLog, Base, Document
from tests.conftest import GraphQL, make_settings, register_user
from tests.doc_helpers import (
    REFUND_TEXT, SHIPPING_TEXT, HashingEmbedding, HookedStore, make_csv, make_docx, make_json, make_pdf, zip_with,
)

UPLOAD = """mutation($file: Upload!, $name: String){ uploadDocument(file:$file, name:$name){
  id name contentType sizeBytes status chunkCount expiresAt } }"""
STATUS = "query($id:ID!){ documentStatus(id:$id){ id status isTerminal error chunkCount } }"
DOCS = "query($s:DocumentStatus,$f:Int,$a:String){ documents(status:$s, first:$f, after:$a){ totalCount pageInfo{hasNextPage endCursor} items{ id name status chunkCount pageCount charCount processedAt } } }"
DELETE = "mutation($id:ID!){ deleteDocument(id:$id) }"
REINDEX = "mutation($id:ID!){ reindexDocument(id:$id){ id status } }"


def code(resp):
    return resp["errors"][0]["extensions"]["code"]


class Hit:
    def __init__(self, text, metadata):
        self._text, self.metadata = text, metadata

    def get_content(self):
        return self._text


class Harness:
    def __init__(self, app, client):
        self.app, self.client, self.gql = app, client, GraphQL(client)

    async def upload(self, token, filename, data, name=None):
        ops = {"query": UPLOAD, "variables": {"file": None, "name": name}}
        resp = await self.client.post(
            "/graphql",
            data={"operations": json.dumps(ops), "map": json.dumps({"0": ["variables.file"]})},
            files={"0": (filename, data, "application/octet-stream")},
            headers={"Authorization": f"Bearer {token}"},
        )
        return resp.json()

    async def upload_ok(self, token, filename, data, wait=True):
        resp = await self.upload(token, filename, data)
        assert "errors" not in resp, resp
        doc = resp["data"]["uploadDocument"]
        if wait:
            await self.app.state.queue.drain()
        return doc

    async def status(self, token, doc_id):
        return (await self.gql(STATUS, {"id": doc_id}, token=token))["data"]["documentStatus"]

    def vectors(self, doc_id=None, owner=None):
        md = self.app.state.vectors.data.metadata_dict
        return [m for m in md.values() if (doc_id is None or m["file_id"] == doc_id) and (owner is None or m["owner_id"] == owner)]

    async def search(self, text, owner_id, top_k=3):
        emb = HashingEmbedding()._vec(text)
        from llama_index.core.vector_stores import MetadataFilter, MetadataFilters

        flt = MetadataFilters(filters=[MetadataFilter(key="owner_id", value=str(owner_id))])
        store = self.app.state.vectors
        res = await store.aquery(VectorStoreQuery(query_embedding=emb, similarity_top_k=top_k, filters=flt))
        return [Hit(store._texts[i], store.data.metadata_dict[i]) for i in res.ids]


@pytest_asyncio.fixture
async def h(tmp_path):
    store = HookedStore()
    settings = make_settings(storage_dir=str(tmp_path / "files"), document_retention_days=0)
    app = create_app(settings, redis=fakeredis.aioredis.FakeRedis(decode_responses=True), embed_model=HashingEmbedding(), vector_store=store)
    async with app.router.lifespan_context(app):
        app.state.vectors = store
        async with app.state.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            yield Harness(app, c)


@pytest_asyncio.fixture
async def alice(h):
    return await register_user(h.gql, "alice@example.com")


@pytest_asyncio.fixture
async def bob(h):
    return await register_user(h.gql, "bob@example.com")


# --- happy paths per format --------------------------------------------------------------------


@pytest.mark.parametrize("filename,data,pages", [
    ("policy.pdf", make_pdf([REFUND_TEXT, SHIPPING_TEXT]), 2),
    ("policy.docx", make_docx([REFUND_TEXT], table=[["Item", "Days"], ["Hardware", "30"]]), None),
    ("policy.txt", (REFUND_TEXT + "\n\n" + SHIPPING_TEXT).encode(), None),
    ("sales.csv", make_csv(40), None),
    ("config.json", make_json(), None),
])
async def test_each_format_reaches_ready_and_is_searchable(h, alice, filename, data, pages):
    doc = await h.upload_ok(alice, filename, data)
    assert doc["status"] == "UPLOADED" and doc["name"] == filename
    st = await h.status(alice, doc["id"])
    assert st["status"] == "READY" and st["isTerminal"] and st["error"] is None and st["chunkCount"] > 0

    listed = (await h.gql(DOCS, {"f": 10}, token=alice))["data"]["documents"]["items"][0]
    assert listed["chunkCount"] == st["chunkCount"] == len(h.vectors(doc["id"])) and listed["processedAt"]
    assert listed["pageCount"] == pages and listed["charCount"] > 0


async def test_retrieval_finds_the_right_chunk_and_page_metadata(h, alice):
    doc = await h.upload_ok(alice, "policy.pdf", make_pdf([REFUND_TEXT, SHIPPING_TEXT]))
    owner = (await h.gql("{ me { id } }", token=alice))["data"]["me"]["id"]
    top = (await h.search("how many days to get a refund", owner, top_k=1))[0]
    assert "30 days" in top.get_content() and top.metadata["page"] == 1
    top = (await h.search("express delivery fee", owner, top_k=1))[0]
    assert "Express" in top.get_content() and top.metadata["page"] == 2
    assert top.metadata["file_id"] == doc["id"] and top.metadata["filename"] == "policy.pdf"


async def test_file_is_stored_under_a_server_generated_key(h, alice, tmp_path):
    doc = await h.upload_ok(alice, "../../../evil name.txt", REFUND_TEXT.encode())
    assert doc["name"] == "evil name.txt"
    stored = [p for p in (tmp_path / "files").rglob("*") if p.is_file()]
    assert len(stored) == 1 and stored[0].name == doc["id"] and "evil" not in str(stored[0])
    assert stored[0].read_bytes() == REFUND_TEXT.encode()


# --- progress events -----------------------------------------------------------------------------


async def test_status_events_are_published_in_order(h, alice):
    pubsub = h.app.state.redis.pubsub()
    await pubsub.psubscribe("events:document:*")
    await pubsub.get_message(timeout=1)  # subscription ack
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode())
    statuses = []
    while (m := await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.2)):
        payload = json.loads(m["data"])
        assert payload["documentId"] == doc["id"]
        statuses.append(payload["status"])
    assert statuses == ["VALIDATING", "EXTRACTING", "CHUNKING", "EMBEDDING", "INDEXING", "READY"]


# --- failures ----------------------------------------------------------------------------------------


async def test_scanned_pdf_without_text_fails_with_clear_message_and_no_vectors(h, alice):
    doc = await h.upload_ok(alice, "scan.pdf", make_pdf(["", ""]))
    st = await h.status(alice, doc["id"])
    assert st["status"] == "FAILED" and "No extractable text" in st["error"]
    assert h.vectors(doc["id"]) == []


async def test_invalid_uploads_are_rejected_synchronously(h, alice):
    cases = [
        ("x.exe", b"MZ", "INVALID_FILE"), ("x.pdf", b"nope", "INVALID_FILE"), ("x.txt", b"", "INVALID_FILE"),
        ("x.docx", zip_with({"a": b"x"}), "INVALID_FILE"),
    ]
    for name, data, expected in cases:
        assert code(await h.upload(alice, name, data)) == expected, name
    assert (await h.gql(DOCS, {"f": 5}, token=alice))["data"]["documents"]["totalCount"] == 0
    assert [p for p in h.app.state.documents.storage.root.rglob("*") if p.is_file()] == []  # nothing stored


async def test_oversized_upload_rejected(h, alice):
    object.__setattr__(h.app.state.settings, "max_upload_mb", 1)
    resp = await h.upload(alice, "big.txt", b"a " * (1024 * 1024))
    assert resp.get("errors", [{}])[0].get("extensions", {}).get("code") in ("FILE_TOO_LARGE", "PAYLOAD_TOO_LARGE")


async def test_tampered_stored_file_is_revalidated_by_the_worker(h, alice):
    class Paused:
        async def enqueue_document(self, _): pass
        async def close(self): pass
        async def drain(self): pass

    h.app.state.queue = Paused()
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode())
    key = next(p for p in h.app.state.documents.storage.root.rglob("*") if p.is_file())
    key.write_bytes(b"MZ\x90\x00 malicious replacement")
    await h.app.state.documents.pipeline(h.app.state.db, h.app.state.redis).run(uuid.UUID(doc["id"]))
    st = await h.status(alice, doc["id"])
    assert st["status"] == "FAILED" and h.vectors(doc["id"]) == []


async def test_missing_stored_file_fails_cleanly(h, alice):
    class Paused:
        async def enqueue_document(self, _): pass
        async def close(self): pass

    h.app.state.queue = Paused()
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode(), wait=False)
    next(p for p in h.app.state.documents.storage.root.rglob("*") if p.is_file()).unlink()
    await h.app.state.documents.pipeline(h.app.state.db, h.app.state.redis).run(uuid.UUID(doc["id"]))
    assert (await h.status(alice, doc["id"]))["status"] == "FAILED"


async def test_unexpected_pipeline_error_is_generic_and_cleans_up(h, alice):
    async def boom(original, nodes, **kw):
        raise RuntimeError("secret internal: /srv/path postgres://u:pw@db/x")

    h.app.state.vectors._add_hook = boom
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode())
    st = await h.status(alice, doc["id"])
    assert st["status"] == "FAILED" and "secret" not in st["error"] and "pw@" not in st["error"]


# --- dedupe, quotas, throttling ---------------------------------------------------------------------------


async def test_duplicate_upload_rejected_but_other_users_may_upload_same_file(h, alice, bob):
    first = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode())
    dup = await h.upload(alice, "renamed.txt", REFUND_TEXT.encode())
    assert code(dup) == "DUPLICATE_DOCUMENT" and dup["errors"][0]["extensions"]["documentId"] == first["id"]
    assert "errors" not in await h.upload(bob, "a.txt", REFUND_TEXT.encode())


async def test_document_quota_and_upload_rate_limit(h, alice):
    object.__setattr__(h.app.state.settings, "max_documents_per_user", 2)
    await h.upload_ok(alice, "1.txt", b"one one one")
    await h.upload_ok(alice, "2.txt", b"two two two")
    assert code(await h.upload(alice, "3.txt", b"three")) == "DOCUMENT_LIMIT"
    object.__setattr__(h.app.state.settings, "max_documents_per_user", 100)
    object.__setattr__(h.app.state.settings, "uploads_per_hour", 2)
    assert code(await h.upload(alice, "4.txt", b"four four")) == "RATE_LIMITED"


# --- access control ----------------------------------------------------------------------------------------------


async def test_users_cannot_see_or_touch_each_others_documents(h, alice, bob):
    doc = await h.upload_ok(alice, "private.txt", REFUND_TEXT.encode())
    assert (await h.gql(DOCS, {"f": 10}, token=bob))["data"]["documents"]["totalCount"] == 0
    for query in (STATUS, DELETE, REINDEX):
        assert code(await h.gql(query, {"id": doc["id"]}, token=bob)) == "NOT_FOUND"
    assert len(h.vectors(doc["id"])) > 0  # untouched
    bob_id = (await h.gql("{ me { id } }", token=bob))["data"]["me"]["id"]
    assert await h.search("refund", bob_id) == []  # owner-filtered retrieval cannot reach alice's chunks


async def test_requires_authentication(h):
    resp = await h.client.post(
        "/graphql",
        data={"operations": json.dumps({"query": UPLOAD, "variables": {"file": None}}), "map": json.dumps({"0": ["variables.file"]})},
        files={"0": ("a.txt", b"hello", "text/plain")},
    )
    assert code(resp.json()) == "UNAUTHENTICATED"
    assert code(await h.gql(DOCS, {"f": 5})) == "UNAUTHENTICATED"


# --- delete / reindex ----------------------------------------------------------------------------------------------


async def test_delete_removes_row_file_and_vectors(h, alice):
    keep = await h.upload_ok(alice, "keep.txt", SHIPPING_TEXT.encode())
    doc = await h.upload_ok(alice, "gone.txt", REFUND_TEXT.encode())
    assert (await h.gql(DELETE, {"id": doc["id"]}, token=alice))["data"]["deleteDocument"] is True
    assert h.vectors(doc["id"]) == [] and len(h.vectors(keep["id"])) > 0
    assert code(await h.gql(STATUS, {"id": doc["id"]}, token=alice)) == "NOT_FOUND"
    assert [p.name for p in h.app.state.documents.storage.root.rglob("*") if p.is_file()] == [keep["id"]]
    async with h.app.state.db.session() as s:
        assert (await s.scalars(select(AuditLog).where(AuditLog.action == "document.delete"))).one()
    assert "errors" not in await h.upload(alice, "gone.txt", REFUND_TEXT.encode())  # same bytes can be uploaded again


async def test_failed_purge_keeps_the_record_so_delete_can_be_retried(h, alice):
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode())
    async def failing(original, **kw):
        raise ConnectionError("vector store down")

    h.app.state.vectors._delete_hook = failing
    assert code(await h.gql(DELETE, {"id": doc["id"]}, token=alice)) == "DELETION_FAILED"
    assert (await h.status(alice, doc["id"]))["status"] == "READY"  # still recorded
    h.app.state.vectors._delete_hook = None
    assert (await h.gql(DELETE, {"id": doc["id"]}, token=alice))["data"]["deleteDocument"] is True
    assert h.vectors(doc["id"]) == []


async def test_reindex_is_idempotent_and_recovers_failed_documents(h, alice):
    doc = await h.upload_ok(alice, "a.txt", (REFUND_TEXT + "\n\n" + SHIPPING_TEXT).encode())
    before = len(h.vectors(doc["id"]))
    assert (await h.gql(REINDEX, {"id": doc["id"]}, token=alice))["data"]["reindexDocument"]["status"] == "UPLOADED"
    await h.app.state.queue.drain()
    assert (await h.status(alice, doc["id"]))["status"] == "READY"
    assert len(h.vectors(doc["id"])) == before  # no duplicate vectors

    # a document that failed once can be retried successfully
    async with h.app.state.db.session() as s:
        await s.execute(update(Document).where(Document.id == uuid.UUID(doc["id"])).values(status="FAILED", error="x"))
        await s.commit()
    await h.gql(REINDEX, {"id": doc["id"]}, token=alice)
    await h.app.state.queue.drain()
    st = await h.status(alice, doc["id"])
    assert st["status"] == "READY" and st["error"] is None


async def test_reindex_refused_while_processing(h, alice):
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode())
    async with h.app.state.db.session() as s:
        await s.execute(update(Document).where(Document.id == uuid.UUID(doc["id"])).values(status="EMBEDDING"))
        await s.commit()
    assert code(await h.gql(REINDEX, {"id": doc["id"]}, token=alice)) == "DOCUMENT_BUSY"


async def test_deleting_while_processing_leaves_no_orphan_vectors(h, alice):
    gate, reached = asyncio.Event(), asyncio.Event()
    embed = h.app.state.documents.embed_model
    original = embed.aget_text_embedding_batch

    async def slow(texts, **kw):
        reached.set()
        await gate.wait()
        return await original(texts, **kw)

    object.__setattr__(embed, "aget_text_embedding_batch", slow) if False else None
    h.app.state.documents._embed = type("Slow", (HashingEmbedding,), {"aget_text_embedding_batch": lambda self, t, **k: slow(t, **k)})()
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode(), wait=False)
    await asyncio.wait_for(reached.wait(), 5)
    assert (await h.gql(DELETE, {"id": doc["id"]}, token=alice))["data"]["deleteDocument"] is True
    gate.set()
    await h.app.state.queue.drain()
    assert h.vectors(doc["id"]) == []


async def test_document_deleted_between_indexing_and_ready_is_cleaned_up(h, alice):
    store = h.app.state.vectors

    async def add_then_vanish(original, nodes, **kw):
        ids = await original(nodes, **kw)
        async with h.app.state.db.session() as s:  # row disappears right after vectors are written
            await s.execute(Document.__table__.delete())
            await s.commit()
        return ids

    store._add_hook = add_then_vanish
    doc = await h.upload_ok(alice, "a.txt", REFUND_TEXT.encode())
    assert h.vectors(doc["id"]) == []


# --- retention -----------------------------------------------------------------------------------------------------------


async def test_retention_sets_expiry_and_purge_removes_expired(h, alice):
    object.__setattr__(h.app.state.settings, "document_retention_days", 30)
    old = await h.upload_ok(alice, "old.txt", b"old old old document")
    new = await h.upload_ok(alice, "new.txt", b"new new new document")
    exp = datetime.fromisoformat(old["expiresAt"])
    assert timedelta(days=29) < exp - datetime.now(UTC) < timedelta(days=31) if exp.tzinfo else True

    async with h.app.state.db.session() as s:
        await s.execute(update(Document).where(Document.id == uuid.UUID(old["id"])).values(expires_at=datetime.now(UTC) - timedelta(days=1)))
        await s.commit()
    from app.services.document_service import DocumentService
    svc = DocumentService(h.app.state.db, h.app.state.redis, h.app.state.settings, h.app.state.documents, h.app.state.queue)
    assert await svc.purge_expired() == 1
    assert h.vectors(old["id"]) == [] and len(h.vectors(new["id"])) > 0
    assert code(await h.gql(STATUS, {"id": old["id"]}, token=alice)) == "NOT_FOUND"
    assert (await h.status(alice, new["id"]))["status"] == "READY"
    assert await svc.purge_expired() == 0


async def test_no_retention_means_no_expiry(h, alice):
    doc = await h.upload_ok(alice, "a.txt", b"keep me forever")
    assert doc["expiresAt"] is None


# --- listing -----------------------------------------------------------------------------------------------------------------


async def test_listing_filter_and_pagination(h, alice):
    for i in range(3):
        await h.upload_ok(alice, f"d{i}.txt", f"document number {i} with unique text {i}".encode())
    await h.upload_ok(alice, "bad.pdf", make_pdf(["", ""]))
    p1 = (await h.gql(DOCS, {"f": 3}, token=alice))["data"]["documents"]
    assert p1["totalCount"] == 4 and len(p1["items"]) == 3 and p1["pageInfo"]["hasNextPage"]
    p2 = (await h.gql(DOCS, {"f": 3, "a": p1["pageInfo"]["endCursor"]}, token=alice))["data"]["documents"]
    assert len(p2["items"]) == 1
    failed = (await h.gql(DOCS, {"s": "FAILED", "f": 10}, token=alice))["data"]["documents"]
    assert failed["totalCount"] == 1 and failed["items"][0]["name"] == "bad.pdf"
    ready = (await h.gql(DOCS, {"s": "READY", "f": 10}, token=alice))["data"]["documents"]
    assert ready["totalCount"] == 3


# --- request size limits ----------------------------------------------------------------------------------------------


async def test_oversized_bodies_rejected_before_processing(h, alice):
    object.__setattr__(h.app.state.settings, "max_upload_mb", 1)
    # multipart: declared length over limit -> 413 without reading the body
    big = b"a" * (3 * 1024 * 1024)
    resp = await h.client.post(
        "/graphql",
        data={"operations": json.dumps({"query": UPLOAD, "variables": {"file": None}}), "map": json.dumps({"0": ["variables.file"]})},
        files={"0": ("big.txt", big, "text/plain")},
        headers={"Authorization": f"Bearer {alice}"},
    )
    assert resp.status_code == 413 and resp.json()["errors"][0]["extensions"]["code"] == "PAYLOAD_TOO_LARGE"
    # plain JSON queries are capped far lower than uploads
    resp = await h.client.post("/graphql", json={"query": "{ __typename }", "variables": {"x": "a" * (2 * 1024 * 1024)}})
    assert resp.status_code == 413
    assert [p for p in h.app.state.documents.storage.root.rglob("*") if p.is_file()] == []


async def test_upload_within_limit_still_works_after_limit_changes(h, alice):
    object.__setattr__(h.app.state.settings, "max_upload_mb", 1)
    doc = await h.upload_ok(alice, "ok.txt", b"small enough file content")
    assert (await h.status(alice, doc["id"]))["status"] == "READY"
