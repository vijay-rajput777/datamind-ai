from llama_index.core.node_parser import SentenceSplitter
from llama_index.core.schema import BaseNode, Document

from app.core.config import Settings


def chunk_documents(documents: list[Document], settings: Settings) -> list[BaseNode]:
    """Sentence-aware chunking with overlap.

    Metadata is attached explicitly after splitting. `owner_id` and `file_id` drive access
    control and deletion, so they must be on every chunk; LlamaIndex would drop them when
    include_metadata=False, which we need so metadata does not eat into the chunk budget.
    """
    splitter = SentenceSplitter(
        chunk_size=settings.chunk_size,
        chunk_overlap=min(settings.chunk_overlap, settings.chunk_size // 2),
        include_metadata=False,
        include_prev_next_rel=False,
    )
    by_id = {d.doc_id: d for d in documents}
    nodes = splitter.get_nodes_from_documents(documents)
    for node in nodes:
        parent = by_id[node.ref_doc_id]
        node.metadata = dict(parent.metadata)
        node.excluded_embed_metadata_keys = list(parent.excluded_embed_metadata_keys)
        node.excluded_llm_metadata_keys = list(parent.excluded_llm_metadata_keys)
        if "owner_id" not in node.metadata or "file_id" not in node.metadata:  # never index unscoped chunks
            raise ValueError("Chunk is missing access-control metadata")
    return nodes
