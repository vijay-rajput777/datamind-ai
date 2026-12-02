"""Response agent: turns results (or schema knowledge) into a natural-language answer."""

import json
import logging

from langchain_core.messages import HumanMessage, SystemMessage

from app.ai.agents.common import AgentDeps, AnalysisState
from app.ai.agents.planner import catalog_text
from app.ai.llm.errors import LLMError
from app.ai.prompts.analysis import RESPONSE_SYSTEM, SCHEMA_ANSWER_SYSTEM, tagged

log = logging.getLogger("datamind.agents.response")


def results_for_prompt(result: dict, max_rows: int) -> str:
    """Only `max_rows` rows are ever shown to the model (0 = none, just shape and size)."""
    rows = result["rows"][:max_rows]
    body = {"columns": result["columns"], "row_count": len(result["rows"]), "truncated": result["truncated"], "rows_shown": len(rows), "rows": rows}
    return json.dumps(body, ensure_ascii=False, default=str)[:12_000]


def fallback_answer(result: dict) -> str:
    n = len(result["rows"])
    suffix = " (more rows exist beyond the limit)" if result["truncated"] else ""
    return f"The query returned {n} row{'s' if n != 1 else ''}{suffix}. See the result table for details."


async def response_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    await deps.checkpoint("response")
    result = state["result"]
    user = (
        tagged("question", state["question"])
        + "\n"
        + f"Query: {state.get('validated_query', '')}\n"
        + tagged("results", results_for_prompt(result, deps.settings.llm_rows_in_prompt))
    )
    try:
        answer = (await deps.llm.complete(RESPONSE_SYSTEM, user)).strip()
    except LLMError as exc:  # the data is already in hand: degrade to a plain summary instead of failing
        log.info("response generation failed (%s); using fallback summary", exc.extensions["code"])
        answer = ""
    await deps.emit("response", "DONE", None)
    return {"answer": answer or fallback_answer(result)}


async def schema_answer_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    await deps.checkpoint("response")
    user = tagged("catalog", catalog_text(deps, 200)) + "\n" + tagged("question", state["question"])
    answer = (await deps.llm.complete(SCHEMA_ANSWER_SYSTEM, user)).strip()
    await deps.emit("response", "DONE", None)
    return {"answer": answer}


async def decline_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    text = state.get("clarification") or (
        "I can only answer questions that analyse this database, and I cannot change data."
    )
    await deps.emit("response", "DONE", state.get("route"))
    return {"answer": text}
