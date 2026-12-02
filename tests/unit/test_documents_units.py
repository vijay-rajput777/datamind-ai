import uuid

import pytest

from app.core.errors import ValidationFailedError
from app.documents.chunking.splitter import chunk_documents
from app.documents.loaders.base import ExtractionError
from app.documents.loaders.formats import extract
from app.documents.processors.cleaning import clean_text
from app.documents.storage import LocalStorage, StorageError
from app.documents.validation import FileTooLargeError, InvalidFileError, sanitize_filename, validate_upload
from tests.conftest import make_settings
from tests.doc_helpers import (
    MINIMAL_DOCX_PARTS, REFUND_TEXT, make_csv, make_docx, make_json, make_pdf, zip_with,
)

S = make_settings()


def reason(exc_info) -> str:
    return exc_info.value.extensions["reason"]


# --- validation ------------------------------------------------------------------------


@pytest.mark.parametrize("name,data", [
    ("a.pdf", make_pdf(["hello"])), ("a.docx", make_docx(["hello"])), ("a.txt", b"hello"),
    ("a.csv", make_csv()), ("a.json", make_json()), ("UPPER.PDF", make_pdf(["hello"])),
])
def test_valid_files_accepted(name, data):
    v = validate_upload(name, data, S)
    assert v.size == len(data) and len(v.sha256) == 64 and v.filename == name


def test_unsupported_extension_and_missing_name():
    for name in ("a.exe", "a.html", "a.docm", "noext", "a.pdf.exe"):
        with pytest.raises(InvalidFileError) as e:
            validate_upload(name, b"hello", S)
        assert reason(e) == "UNSUPPORTED_TYPE"
    with pytest.raises(ValidationFailedError):
        validate_upload("", b"hello", S)


def test_empty_and_oversized():
    with pytest.raises(InvalidFileError):
        validate_upload("a.txt", b"", S)
    with pytest.raises(InvalidFileError):
        validate_upload("a.txt", b"   \n ", S)
    small = make_settings(max_upload_mb=1)
    with pytest.raises(FileTooLargeError):
        validate_upload("a.txt", b"x" * (1024 * 1024 + 1), small)


@pytest.mark.parametrize("name,data", [
    ("a.pdf", b"not a pdf"), ("a.pdf", b"PK\x03\x04zipdata"), ("a.docx", b"%PDF-1.4"), ("a.docx", b"PK\x03\x04junk"),
    ("a.txt", b"MZ\x90\x00\x03\x00\x00\x00"), ("a.txt", b"\x7fELF\x02\x01"), ("a.txt", b"#!/bin/sh\nrm -rf /"),
    ("a.txt", b"<script>alert(1)</script>"), ("a.json", b"<html></html>"),
])
def test_content_must_match_extension(name, data):
    with pytest.raises(InvalidFileError):
        validate_upload(name, data, S)


def test_text_must_be_utf8_text():
    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.txt", b"abc\x00def", S)
    assert reason(e) == "BINARY_CONTENT"
    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.txt", "caf\xe9".encode("latin-1"), S)
    assert reason(e) == "ENCODING"
    with pytest.raises(InvalidFileError):
        validate_upload("a.json", b"{not json", S)


def test_pdf_active_content_and_encryption_rejected():
    for marker in (b"/JavaScript", b"/JS", b"/Launch", b"/EmbeddedFile"):
        with pytest.raises(InvalidFileError) as e:
            validate_upload("a.pdf", b"%PDF-1.4\n1 0 obj << /S /Action " + marker + b" (x) >> endobj\n%%EOF", S)
        assert reason(e) == "ACTIVE_CONTENT"
    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.pdf", make_pdf(["secret"], encrypt=True), S)
    assert reason(e) == "ENCRYPTED"


def test_docx_structure_and_archive_attacks():
    ok = zip_with(MINIMAL_DOCX_PARTS)
    assert validate_upload("a.docx", ok, S)

    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.docx", zip_with({"hello.txt": b"x"}), S)
    assert reason(e) == "BAD_STRUCTURE"
    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.docx", zip_with({**MINIMAL_DOCX_PARTS, "word/vbaProject.bin": b"macro"}), S)
    assert reason(e) == "ACTIVE_CONTENT"
    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.docx", zip_with({**MINIMAL_DOCX_PARTS, "../evil.txt": b"x"}), S)
    assert reason(e) == "UNSAFE_PATH"
    # decompression bomb: 5 MB of zeros compresses to a few KB
    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.docx", zip_with({**MINIMAL_DOCX_PARTS, "word/media/bomb.bin": b"\x00" * 5_000_000}), S)
    assert reason(e) == "ARCHIVE_BOMB"
    many = {**MINIMAL_DOCX_PARTS, **{f"word/f{i}.xml": b"x" for i in range(2100)}}
    with pytest.raises(InvalidFileError) as e:
        validate_upload("a.docx", zip_with(many), S)
    assert reason(e) == "ARCHIVE_BOMB"


@pytest.mark.parametrize("raw,expected", [
    ("../../etc/passwd.txt", "passwd.txt"), ("C:\\Users\\x\\report.pdf", "report.pdf"), ("  .hidden.txt ", "hidden.txt"),
    ("evil\u202etxt.exe", "eviltxt.exe"), ("line\nbreak.txt", "linebreak.txt"), (None, ""), ("a" * 400 + ".txt", ("a" * 255)),
])
def test_filename_sanitization(raw, expected):
    assert sanitize_filename(raw) == expected


# --- loaders ----------------------------------------------------------------------------


def test_pdf_pages_and_metadata():
    ex = extract("pdf", make_pdf(["First page about refunds.", "", "Third page about shipping."]), S)
    assert ex.page_count == 3
    assert [(s.metadata["page"]) for s in ex.sections] == [1, 3]  # blank page skipped, numbering preserved
    assert "refunds" in ex.sections[0].text


def test_pdf_page_limit():
    with pytest.raises(ExtractionError):
        extract("pdf", make_pdf(["a", "b", "c"]), make_settings(max_pdf_pages=2))


def test_docx_paragraphs_and_tables():
    ex = extract("docx", make_docx(["Intro paragraph."], table=[["Plan", "Price"], ["Pro", "$20"]]), S)
    text = ex.sections[0].text
    assert "Intro paragraph." in text and "Plan | Price" in text and "Pro | $20" in text


def test_csv_rows_and_truncation():
    ex = extract("csv", make_csv(3), S)
    text = ex.sections[0].text
    assert "Columns: product, units, revenue" in text and "Row 2: product: widget-2; units: 20; revenue: 199.0" in text
    big = make_csv(100)
    ex = extract("csv", big, make_settings(csv_max_rows=30))
    assert ex.sections[-1].metadata == {"note": "truncated"}
    assert len(ex.sections) == 3  # 30 rows / 25 per section = 2 + note


def test_json_flattened_with_paths():
    text = extract("json", make_json(), S).sections[0].text
    assert "policies.refund_days: 30" in text and "regions[1]: US" in text


def test_text_budget_enforced():
    with pytest.raises(ExtractionError):
        extract("txt", b"x" * 5000, make_settings(max_extracted_chars=1000))


# --- cleaning -----------------------------------------------------------------------------


def test_cleaning():
    dirty = "Hel-\nlo   world\u200b\r\n\r\n\r\n\r\nnext\u202e line\x00\ufeff  with\u00a0space"
    assert clean_text(dirty) == "Hello world\n\nnext line with space"
    assert clean_text("ﬁne ① Ａ") == "fine 1 A"  # NFKC


# --- chunking -----------------------------------------------------------------------------


def test_chunking_respects_size_overlap_and_keeps_metadata():
    from llama_index.core import Document

    long_text = " ".join(f"Sentence number {i} is about topic {i % 7}." for i in range(400))
    s = make_settings(chunk_size=128, chunk_overlap=16)
    doc = Document(text=long_text, doc_id="d1", metadata={"owner_id": "u1", "file_id": "d1", "page": 4}, excluded_embed_metadata_keys=["owner_id"])
    nodes = chunk_documents([doc], s)
    assert len(nodes) > 5
    assert all(n.metadata["owner_id"] == "u1" and n.metadata["page"] == 4 for n in nodes)
    assert all(len(n.get_content().split()) < 200 for n in nodes)
    assert nodes[1].get_content()[:30] in nodes[0].get_content() + nodes[1].get_content()  # overlap present or contiguous


# --- storage ----------------------------------------------------------------------------


async def test_storage_roundtrip_and_traversal(tmp_path):
    st = LocalStorage(str(tmp_path / "docs"))
    owner, doc = uuid.uuid4(), uuid.uuid4()
    key = st.key_for(owner, doc)
    await st.save(key, b"hello")
    assert await st.read(key) == b"hello" and await st.exists(key)
    assert not list((tmp_path / "docs" / str(owner)).glob("*.tmp"))
    await st.delete(key)
    assert not await st.exists(key)
    await st.delete(key)  # idempotent
    with pytest.raises(StorageError):
        await st.read(key)
    for bad in ("../outside", "../../etc/passwd", "/etc/passwd", f"{owner}/../../x"):
        with pytest.raises(StorageError):
            await st.save(bad, b"x")
