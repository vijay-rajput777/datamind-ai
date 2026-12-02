"""Sample documents and a lexical embedding model for document tests."""

import hashlib
import io
import json
import math
import re
import zipfile
from typing import Any

from llama_index.core.base.embeddings.base import BaseEmbedding
from app.documents.indexing.vector_store import MemoryVectorStore
from pydantic import PrivateAttr

DIM = 256


class HashingEmbedding(BaseEmbedding):
    """Bag-of-words hashing embedding: deterministic, offline, and lexically meaningful, so
    retrieval tests can assert that the right chunk is found. (The real model runs in
    tests/integration/test_real_documents.py.)"""

    def __init__(self, **kw: Any) -> None:
        super().__init__(model_name="hashing-test", **kw)

    @staticmethod
    def _vec(text: str) -> list[float]:
        v = [0.0] * DIM
        for tok in re.findall(r"[a-z0-9]+", text.lower()):
            h = int.from_bytes(hashlib.md5(tok.encode()).digest()[:4], "big")
            v[h % DIM] += 1.0
        norm = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / norm for x in v]

    def _get_query_embedding(self, query: str) -> list[float]:
        return self._vec(query)

    def _get_text_embedding(self, text: str) -> list[float]:
        return self._vec(text)

    async def _aget_query_embedding(self, query: str) -> list[float]:
        return self._vec(query)

    async def _aget_text_embedding(self, text: str) -> list[float]:
        return self._vec(text)


REFUND_TEXT = (
    "Refund policy. Customers may return any product within 30 days of purchase for a full refund. "
    "Refunds are issued to the original payment method within five business days. "
    "Digital goods are non-refundable once downloaded."
)
SHIPPING_TEXT = (
    "Shipping information. Standard delivery takes three to five working days. "
    "Express delivery is available for an additional fee and arrives next day."
)


def make_pdf(pages: list[str], encrypt: bool = False) -> bytes:
    import pymupdf

    doc = pymupdf.open()
    for text in pages:
        page = doc.new_page()
        if text:
            page.insert_textbox(pymupdf.Rect(50, 50, 550, 780), text, fontsize=11)
    if encrypt:
        return doc.tobytes(encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="u")
    return doc.tobytes()


def make_docx(paragraphs: list[str], table: list[list[str]] | None = None) -> bytes:
    import docx

    d = docx.Document()
    for p in paragraphs:
        d.add_paragraph(p)
    if table:
        t = d.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, val in enumerate(row):
                t.cell(r, c).text = val
    buf = io.BytesIO()
    d.save(buf)
    return buf.getvalue()


def make_csv(rows: int = 3) -> bytes:
    lines = ["product,units,revenue"] + [f"widget-{i},{i * 10},{i * 99.5}" for i in range(1, rows + 1)]
    return ("\n".join(lines) + "\n").encode()


def make_json() -> bytes:
    return json.dumps({"company": "Acme", "policies": {"refund_days": 30, "warranty": "two years"}, "regions": ["EU", "US"]}).encode()


def zip_with(entries: dict[str, bytes], compress: int = zipfile.ZIP_DEFLATED) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compress) as z:
        for name, data in entries.items():
            z.writestr(name, data)
    return buf.getvalue()


MINIMAL_DOCX_PARTS = {
    "[Content_Types].xml": b"<Types/>",
    "word/document.xml": b"<w:document/>",
}


class HookedStore(MemoryVectorStore):
    """Real in-memory LlamaIndex store whose add/delete can be intercepted to inject faults."""

    _add_hook: Any = PrivateAttr(default=None)
    _delete_hook: Any = PrivateAttr(default=None)

    async def async_add(self, nodes, **kw):
        if self._add_hook:
            return await self._add_hook(super().async_add, nodes, **kw)
        return await super().async_add(nodes, **kw)

    async def adelete_nodes(self, node_ids=None, filters=None, **kw):
        if self._delete_hook:
            return await self._delete_hook(super().adelete_nodes, node_ids=node_ids, filters=filters, **kw)
        return await super().adelete_nodes(node_ids=node_ids, filters=filters, **kw)
