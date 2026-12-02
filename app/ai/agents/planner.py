from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.ai.agents.common import AgentDeps, AnalysisState
from app.ai.prompts.analysis import PLANNER_SYSTEM, tagged
from app.ai.prompts.schema import clean_untrusted

NEEDS_DB = {"database", "schema", "hybrid"}
NEEDS_DOCS = {"document", "hybrid"}


class Plan(BaseModel):
    route: Literal["database", "schema", "document", "hybrid", "clarify", "unsupported"]
    reasoning: str = Field(max_length=500, description="One or two sentences")
    clarification: str | None = Field(default=None, max_length=500)


def catalog_text(deps: AgentDeps, limit: int = 100) -> str:
    lines: list[str] = []
    if deps.has_database:
        lines.append("DATABASE: " + (clean_untrusted(deps.overview, 1200) or "(no overview)"))
        for t in deps.schema.tables[:limit]:
            note = clean_untrusted(deps.table_descriptions.get(t.name), 160)
            lines.append(f"- {clean_untrusted(t.name, 128)} ({len(t.columns)} columns){': ' + note if note else ''}")
        if len(deps.schema.tables) > limit:
            lines.append(f"... and {len(deps.schema.tables) - limit} more tables")
    else:
        lines.append("DATABASE: none connected")
    if deps.has_documents:
        lines.append("DOCUMENTS:")
        lines += [f"- {clean_untrusted(d.filename, 120)}" for d in deps.documents[:50]]
    else:
        lines.append("DOCUMENTS: none")
    return "\n".join(lines)


def settle_route(route: str, deps: AgentDeps) -> tuple[str, str | None]:
    """Never trust the model to respect what is actually available: degrade or decline."""
    needs_db, needs_docs = route in NEEDS_DB, route in NEEDS_DOCS
    if route == "hybrid" and not (deps.has_database and deps.has_documents):
        route = "database" if deps.has_database else "document" if deps.has_documents else "unsupported"
        needs_db, needs_docs = route in NEEDS_DB, route in NEEDS_DOCS
    if needs_db and not deps.has_database:
        return "unsupported", "No database is connected to this question, so I cannot look that up."
    if needs_docs and not deps.has_documents:
        return "unsupported", "No ready documents were selected for this question."
    return route, None


async def planner_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    await deps.checkpoint("planner")
    plan = await deps.llm.structured(
        [SystemMessage(PLANNER_SYSTEM), HumanMessage(tagged("catalog", catalog_text(deps)) + "\n" + tagged("question", state["question"]))],
        Plan,
    )
    route, override = settle_route(plan.route, deps)
    await deps.emit("planner", "DONE", route)
    return {"route": route, "plan_reasoning": plan.reasoning, "clarification": override or plan.clarification}
