"""Document + RAG agents: retrieve passages from the user's documents, then answer with citations."""

import logging

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.ai.agents.common import AgentDeps, AnalysisState
from app.ai.agents.response import fallback_answer, results_for_prompt
from app.ai.prompts.analysis import GROUNDED_SYSTEM, RESULTS_NOTE, tagged
from app.ai.prompts.schema import clean_untrusted
from app.guardrails.types import merge
from app.rag.retriever import Passage

log = logging.getLogger("datamind.agents.rag")
SNIPPET_CHARS = 300
NOT_FOUND = "I could not find this in your documents."


class GroundedAnswer(BaseModel):
    answer: str = Field(max_length=4000)
    sufficient: bool = Field(description="False if the passages do not contain the answer")
    citations: list[int] = Field(default_factory=list, description="Numbers of the passages used")


def format_passages(passages: list[Passage]) -> str:
    out = []
    for i, p in enumerate(passages, 1):
        where = f"{clean_untrusted(p.filename, 120)}" + (f", page {p.page}" if p.page else "")
        out.append(f"[{i}] ({where})\n{p.text}")
    return "\n\n".join(out)


def citation_for(p: Passage) -> dict:
    return {
        "documentId": p.document_id,
        "filename": p.filename,
        "page": p.page,
        "chunkIndex": p.chunk_index,
        "snippet": p.text[:SNIPPET_CHARS],
        "score": p.score,
    }


async def retrieve_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    """Document agent: searches only the documents in scope for this question."""
    await deps.checkpoint("document")
    assert deps.retriever is not None and deps.owner_id is not None
    passages = await deps.retriever.search(deps.owner_id, state["question"], [d.id for d in deps.documents])
    passages, found = deps.guard.screen_passages(passages)
    await deps.emit("document", "DONE", f"{len(passages)} passages")
    return {"passages": passages, "guardrails": merge(state.get("guardrails"), found)}


async def grounded_answer_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    """RAG agent: answer strictly from the passages (and query results on the hybrid route)."""
    await deps.checkpoint("rag")
    passages: list[Passage] = state.get("passages") or []
    result = state.get("result")
    if not passages:
        if result:  # hybrid with nothing found in documents: the data answer still stands
            answer = fallback_answer(result) + " No relevant passages were found in your documents."
        else:
            answer = NOT_FOUND
        await deps.emit("rag", "DONE", "no passages")
        return {"answer": answer, "citations": []}

    user = tagged("passages", format_passages(passages))
    if result:
        user += "\n" + tagged("results", results_for_prompt(result, deps.settings.llm_rows_in_prompt))
    user += "\n" + tagged("question", state["question"])
    system = GROUNDED_SYSTEM.format(results_note=RESULTS_NOTE if result else "")
    out = await deps.llm.structured([SystemMessage(system), HumanMessage(user)], GroundedAnswer)

    # Citations are validated against what was actually retrieved: the model cannot cite what it never saw.
    cited = sorted({n for n in out.citations if 1 <= n <= len(passages)})
    if not out.sufficient and not result:
        answer, citations = out.answer.strip() or NOT_FOUND, []
    else:
        answer, citations = out.answer.strip(), [citation_for(passages[n - 1]) for n in cited]
        if not citations and out.sufficient:
            log.info("answer claimed sufficiency without valid citations")
            answer = (answer + "\n\n(Unverified: no source passage was cited.)").strip()
    await deps.emit("rag", "DONE", f"{len(citations)} citations")
    return {"answer": answer or NOT_FOUND, "citations": citations}
