"""Format-specific text extraction. All functions are blocking: call them via a worker thread."""

import io
import json

from app.core.config import Settings
from app.documents.loaders.base import Extraction, ExtractionError, Section


def load_pdf(data: bytes, settings: Settings) -> Extraction:
    import pymupdf as fitz  # PyMuPDF

    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception:
        raise ExtractionError("The PDF could not be read") from None
    with doc:
        if doc.needs_pass or doc.is_encrypted:
            raise ExtractionError("Encrypted PDFs are not supported")
        if doc.page_count > settings.max_pdf_pages:
            raise ExtractionError(f"PDFs may have at most {settings.max_pdf_pages} pages")
        sections, total = [], 0
        for index in range(doc.page_count):
            text = doc.load_page(index).get_text("text")
            if text.strip():
                sections.append(Section(text, {"page": index + 1}))
                total += len(text)
                if total > settings.max_extracted_chars:
                    raise ExtractionError("The document contains too much text")
        return Extraction(sections, page_count=doc.page_count)


def load_docx(data: bytes, settings: Settings) -> Extraction:
    import docx

    try:
        document = docx.Document(io.BytesIO(data))
    except Exception:
        raise ExtractionError("The DOCX could not be read") from None
    parts = [p.text for p in document.paragraphs if p.text.strip()]
    for table in document.tables:  # tables carry facts that paragraph iteration misses
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))
    text = "\n".join(parts)
    if len(text) > settings.max_extracted_chars:
        raise ExtractionError("The document contains too much text")
    return Extraction([Section(text)] if text.strip() else [])


def load_txt(data: bytes, settings: Settings) -> Extraction:
    text = data.decode("utf-8-sig", errors="replace")
    if len(text) > settings.max_extracted_chars:
        raise ExtractionError("The document contains too much text")
    return Extraction([Section(text)] if text.strip() else [])


_ROWS_PER_SECTION = 25


def load_csv(data: bytes, settings: Settings) -> Extraction:
    import pandas as pd

    try:
        df = pd.read_csv(
            io.BytesIO(data), dtype=str, keep_default_na=False, nrows=settings.csv_max_rows + 1, sep=None,
            engine="python", on_bad_lines="skip", encoding="utf-8-sig",
        )
    except Exception:
        raise ExtractionError("The CSV could not be parsed") from None
    if df.empty:
        return Extraction([])
    truncated = len(df) > settings.csv_max_rows
    df = df.head(settings.csv_max_rows)
    columns = [str(c).strip() for c in df.columns]
    sections, total = [], 0
    for start in range(0, len(df), _ROWS_PER_SECTION):
        block = df.iloc[start : start + _ROWS_PER_SECTION]
        lines = [f"Columns: {', '.join(columns)}"] if start == 0 else []
        for offset, row in enumerate(block.itertuples(index=False), start=start + 1):
            lines.append(f"Row {offset}: " + "; ".join(f"{c}: {v}" for c, v in zip(columns, row) if str(v).strip()))
        text = "\n".join(lines)
        total += len(text)
        if total > settings.max_extracted_chars:
            raise ExtractionError("The document contains too much text")
        sections.append(Section(text, {"rows": f"{start + 1}-{start + len(block)}"}))
    if truncated:
        sections.append(Section(f"(Only the first {settings.csv_max_rows} rows were indexed.)", {"note": "truncated"}))
    return Extraction(sections)


def _flatten(value, prefix: str, out: list[str], budget: list[int], depth: int = 0) -> None:
    if budget[0] <= 0 or depth > 20:
        return
    if isinstance(value, dict):
        for k, v in value.items():
            _flatten(v, f"{prefix}.{k}" if prefix else str(k), out, budget, depth + 1)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _flatten(v, f"{prefix}[{i}]", out, budget, depth + 1)
    else:
        line = f"{prefix}: {value}"
        out.append(line)
        budget[0] -= len(line) + 1


def load_json(data: bytes, settings: Settings) -> Extraction:
    try:
        parsed = json.loads(data.decode("utf-8-sig"))
    except (ValueError, RecursionError):
        raise ExtractionError("The JSON could not be parsed") from None
    items = parsed if isinstance(parsed, list) else [parsed]
    budget = [settings.max_extracted_chars]
    sections, block, block_lines = [], [], 0
    for i, item in enumerate(items, start=1):
        lines: list[str] = []
        _flatten(item, f"item[{i}]" if isinstance(parsed, list) else "", lines, budget)
        block.extend(lines)
        block_lines += 1
        if block_lines >= 10:
            sections.append(Section("\n".join(block), {"items": f"{i - 9}-{i}"}))
            block, block_lines = [], 0
        if budget[0] <= 0:
            break
    if block:
        sections.append(Section("\n".join(block)))
    return Extraction([s for s in sections if s.text.strip()])


LOADERS = {"pdf": load_pdf, "docx": load_docx, "txt": load_txt, "csv": load_csv, "json": load_json}


def extract(extension: str, data: bytes, settings: Settings) -> Extraction:
    try:
        loader = LOADERS[extension]
    except KeyError:
        raise ExtractionError("Unsupported file type") from None
    return loader(data, settings)
