"""Loaders turn validated bytes into text sections wrapped as LlamaIndex Documents."""

from dataclasses import dataclass, field

from llama_index.core import Document


class ExtractionError(Exception):
    """Raised with a client-safe message."""

    def __init__(self, public_message: str) -> None:
        super().__init__(public_message)
        self.public_message = public_message


@dataclass
class Section:
    text: str
    metadata: dict = field(default_factory=dict)  # e.g. {"page": 3}


@dataclass
class Extraction:
    sections: list[Section]
    page_count: int | None = None

    @property
    def char_count(self) -> int:
        return sum(len(s.text) for s in self.sections)

    def to_documents(self, base_metadata: dict, doc_id: str) -> list[Document]:
        """One LlamaIndex Document per section; they share ref doc id via metadata, and the
        index is keyed by `doc_id` so the whole file can be removed in one call."""
        docs = []
        for i, s in enumerate(self.sections):
            docs.append(
                Document(
                    text=s.text,
                    doc_id=doc_id if len(self.sections) == 1 else f"{doc_id}:{i}",
                    metadata={**base_metadata, **s.metadata},
                    excluded_embed_metadata_keys=["owner_id", "file_id"],
                    excluded_llm_metadata_keys=["owner_id", "file_id"],
                )
            )
        return docs
