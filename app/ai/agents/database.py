"""Database agent: explores the stored schema with LangChain tools to gather query context."""

import json
import logging

from langchain_core.messages import HumanMessage, SystemMessage, ToolMessage

from app.ai.agents.common import AgentDeps, AnalysisState
from app.ai.llm.errors import LLMError
from app.ai.prompts.analysis import DATABASE_AGENT_SYSTEM, tagged
from app.ai.prompts.schema import clean_untrusted
from app.ai.tools.schema_tools import build_schema_tools

log = logging.getLogger("datamind.agents.database")
MAX_CALLS_PER_ROUND = 5
FALLBACK_TABLES = 15


def _fallback_context(deps: AgentDeps) -> str:
    """Compact description of (up to FALLBACK_TABLES) tables when tool exploration gave nothing usable."""
    out = []
    for t in deps.schema.tables[:FALLBACK_TABLES]:
        cols = ", ".join(f"{clean_untrusted(c.name, 100)} {c.type}" for c in t.columns[:60])
        fks = "; ".join(f"{','.join(f.columns)} -> {f.ref_table}({','.join(f.ref_columns)})" for f in t.foreign_keys)
        out.append(f"TABLE {clean_untrusted(t.name, 128)}: {cols}" + (f"\n  FOREIGN KEYS: {fks}" if fks else ""))
    return "\n".join(out)


def _table_context(payload: str) -> str | None:
    try:
        d = json.loads(payload)
    except json.JSONDecodeError:
        return None
    if "columns" not in d:
        return None
    cols = ", ".join(f"{c['name']} {c['type']}" for c in d["columns"])
    fks = "; ".join(f"{','.join(f['columns'])} -> {f['references']}" for f in d.get("foreign_keys", []))
    note = f" -- {d['description']}" if d.get("description") else ""
    return f"TABLE {d['table']}{note}: {cols}" + (f"\n  PRIMARY KEY: {', '.join(d.get('primary_key') or [])}" if d.get("primary_key") else "") + (f"\n  FOREIGN KEYS: {fks}" if fks else "")


async def database_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    await deps.checkpoint("database")
    tools = {t.name: t for t in build_schema_tools(deps.schema, deps.table_descriptions)}
    gathered: dict[str, str] = {}
    messages = [SystemMessage(DATABASE_AGENT_SYSTEM), HumanMessage(tagged("question", state["question"]))]
    try:
        for _ in range(deps.settings.agent_max_tool_rounds):
            await deps.checkpoint("database")
            reply = await deps.llm.invoke(messages, tools=list(tools.values()))
            if not reply.tool_calls:
                break
            messages.append(reply)
            for call in reply.tool_calls[:MAX_CALLS_PER_ROUND]:
                tool = tools.get(call["name"])
                try:
                    out = await tool.ainvoke(call["args"]) if tool else json.dumps({"error": "unknown tool"})
                except Exception:  # noqa: BLE001 - invalid model arguments are reported back, not raised
                    out = json.dumps({"error": "invalid arguments"})
                if tool and call["name"] == "describe_table":
                    ctx = _table_context(out)
                    if ctx:
                        gathered[ctx.split(":", 1)[0]] = ctx
                messages.append(ToolMessage(content=str(out)[:6000], tool_call_id=call["id"]))
    except LLMError as exc:
        # Exploration is an optimisation; the schema fallback still lets SQL generation proceed.
        log.info("schema exploration failed (%s); using fallback context", exc.extensions["code"])
    context = "\n".join(gathered.values()) or _fallback_context(deps)
    await deps.emit("database", "DONE", f"{len(gathered)} tables" if gathered else "fallback")
    return {"context": context}
