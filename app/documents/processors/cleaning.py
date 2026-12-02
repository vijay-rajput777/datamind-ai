import re
import unicodedata

from app.documents.loaders.base import Extraction, Section

_CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f​-‏‪-‮⁠-⁤﻿]")
_HYPHEN_BREAK = re.compile(r"(\w)-\n(\w)")
_SPACES = re.compile(r"[ \t ]+")
_BLANKS = re.compile(r"\n{3,}")


def clean_text(text: str) -> str:
    """Normalise without changing meaning: unicode form, invisible/control characters (including
    bidi overrides sometimes used to hide text), PDF hyphenation, and runaway whitespace."""
    text = unicodedata.normalize("NFKC", text)
    text = _CONTROL.sub("", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _HYPHEN_BREAK.sub(r"\1\2", text)
    text = _SPACES.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _BLANKS.sub("\n\n", text).strip()


def clean_extraction(extraction: Extraction) -> Extraction:
    sections = []
    for s in extraction.sections:
        cleaned = clean_text(s.text)
        if cleaned:
            sections.append(Section(cleaned, s.metadata))
    return Extraction(sections, extraction.page_count)
