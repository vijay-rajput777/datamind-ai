"""Upload validation. The declared filename and content type are never trusted: the extension
must be allowed AND the bytes must actually look like that format and carry no active content."""

import csv
import hashlib
import io
import json
import posixpath
import re
import unicodedata
import zipfile
from dataclasses import dataclass

from app.core.config import Settings
from app.core.errors import DataMindError, ValidationFailedError


class InvalidFileError(DataMindError):
    code = "INVALID_FILE"


class FileTooLargeError(DataMindError):
    code = "FILE_TOO_LARGE"


CONTENT_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "txt": "text/plain",
    "csv": "text/csv",
    "json": "application/json",
}

_EXECUTABLE_MAGIC = (b"MZ", b"\x7fELF", b"#!", b"\xca\xfe\xba\xbe", b"\xcf\xfa\xed\xfe", b"<?php", b"<script", b"<html", b"<!DOCTYPE")
_PDF_ACTIVE = re.compile(rb"/(JavaScript|JS|Launch|RichMedia|EmbeddedFile)\b")
_ZIP_MAX_ENTRIES = 2000
_ZIP_MAX_UNCOMPRESSED = 200 * 1024 * 1024
_ZIP_MAX_RATIO = 100


@dataclass(frozen=True)
class ValidatedFile:
    filename: str
    extension: str
    content_type: str
    size: int
    sha256: str


def sanitize_filename(name: str | None) -> str:
    """Display name only: no path parts, no control or bidi-override characters."""
    name = (name or "").replace("\\", "/")
    name = posixpath.basename(name)
    name = unicodedata.normalize("NFKC", name)
    name = "".join(c for c in name if c.isprintable() and unicodedata.category(c) not in ("Cf", "Cc"))
    name = name.strip(" .")
    return name[:255]


def _extension(filename: str) -> str:
    return filename.rsplit(".", 1)[-1].lower() if "." in filename else ""


def _decode_text(data: bytes) -> str:
    if b"\x00" in data:
        raise InvalidFileError("The file contains binary data and is not valid text", reason="BINARY_CONTENT")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise InvalidFileError("Text files must be UTF-8 encoded", reason="ENCODING") from None


def _check_pdf(data: bytes) -> None:
    if not data.startswith(b"%PDF-"):
        raise InvalidFileError("The file is not a valid PDF", reason="BAD_SIGNATURE")
    if b"/Encrypt" in data[-4096:] or b"/Encrypt" in data[:4096]:
        raise InvalidFileError("Encrypted PDFs are not supported", reason="ENCRYPTED")
    if _PDF_ACTIVE.search(data):
        raise InvalidFileError("The PDF contains active content (scripts, launch actions or embedded files)", reason="ACTIVE_CONTENT")


def _check_docx(data: bytes) -> None:
    if not data.startswith(b"PK"):
        raise InvalidFileError("The file is not a valid DOCX", reason="BAD_SIGNATURE")
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except zipfile.BadZipFile:
        raise InvalidFileError("The file is not a valid DOCX", reason="BAD_SIGNATURE") from None
    if len(infos) > _ZIP_MAX_ENTRIES:
        raise InvalidFileError("The archive has too many entries", reason="ARCHIVE_BOMB")
    total = 0
    names = set()
    for info in infos:
        names.add(info.filename)
        if info.filename.startswith(("/", "..")) or ".." in info.filename.split("/") or "\\" in info.filename:
            raise InvalidFileError("The archive contains unsafe paths", reason="UNSAFE_PATH")
        if info.flag_bits & 0x1:
            raise InvalidFileError("Encrypted documents are not supported", reason="ENCRYPTED")
        total += info.file_size
        if info.compress_size and info.file_size / info.compress_size > _ZIP_MAX_RATIO and info.file_size > 1_000_000:
            raise InvalidFileError("The archive is suspiciously compressed", reason="ARCHIVE_BOMB")
    if total > _ZIP_MAX_UNCOMPRESSED:
        raise InvalidFileError("The archive expands too large", reason="ARCHIVE_BOMB")
    if "word/document.xml" not in names:
        raise InvalidFileError("The file is not a Word document", reason="BAD_STRUCTURE")
    if any(n.endswith("vbaProject.bin") or n.startswith("word/embeddings/") or "/activeX/" in n for n in names):
        raise InvalidFileError("The document contains macros or embedded objects", reason="ACTIVE_CONTENT")


def _check_text_like(ext: str, data: bytes) -> None:
    head = data[:64].lstrip()
    if any(head.lower().startswith(sig.lower()) for sig in _EXECUTABLE_MAGIC):
        raise InvalidFileError("The file content does not match its type", reason="MIME_MISMATCH")
    text = _decode_text(data)
    if not text.strip():
        raise InvalidFileError("The file is empty", reason="EMPTY")
    if ext == "json":
        try:
            json.loads(text)
        except (ValueError, RecursionError):
            raise InvalidFileError("The file is not valid JSON", reason="BAD_STRUCTURE") from None
    elif ext == "csv":
        try:
            rows = csv.reader(io.StringIO(text[:100_000]))
            next(rows)
        except (csv.Error, StopIteration):
            raise InvalidFileError("The file is not valid CSV", reason="BAD_STRUCTURE") from None


def validate_upload(filename: str | None, data: bytes, settings: Settings) -> ValidatedFile:
    name = sanitize_filename(filename)
    if not name:
        raise ValidationFailedError("A file name is required", field="file")
    ext = _extension(name)
    if ext not in settings.allowed_extensions or ext not in CONTENT_TYPES:
        raise InvalidFileError(
            f"Unsupported file type. Allowed: {', '.join(settings.allowed_extensions)}", reason="UNSUPPORTED_TYPE"
        )
    if not data:
        raise InvalidFileError("The file is empty", reason="EMPTY")
    if len(data) > settings.max_upload_mb * 1024 * 1024:
        raise FileTooLargeError(f"Files may be at most {settings.max_upload_mb} MB")

    if ext == "pdf":
        _check_pdf(data)
    elif ext == "docx":
        _check_docx(data)
    else:
        _check_text_like(ext, data)
    return ValidatedFile(name, ext, CONTENT_TYPES[ext], len(data), hashlib.sha256(data).hexdigest())


async def read_limited(upload, max_bytes: int) -> bytes:
    """Read an upload stream, aborting as soon as it exceeds the limit (never buffers unbounded)."""
    chunks, total = [], 0
    while True:
        chunk = await upload.read(1024 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise FileTooLargeError(f"Files may be at most {max_bytes // (1024 * 1024)} MB")
        chunks.append(chunk)
    return b"".join(chunks)
