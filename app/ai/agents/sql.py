"""SQL agent: generate, validate and execute a read-only query, repairing from feedback."""

import logging

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field

from app.ai.agents.common import AgentDeps, AnalysisFailed, AnalysisState
from app.ai.prompts.analysis import MONGO_FORM_RULES, SQL_FORM_RULES, SQL_SYSTEM, tagged
from app.ai.sql.mongo import parse_mongo_query
from app.ai.sql.validator import QueryRejected, validate_sql
from app.connectors.errors import QueryFailed
from app.connectors.types import ConnectionType
from app.guardrails.types import merge

log = logging.getLogger("datamind.agents.sql")

LABELS = {ConnectionType.POSTGRESQL: "PostgreSQL", ConnectionType.MYSQL: "MySQL", ConnectionType.MONGODB: "MongoDB"}


class GeneratedQuery(BaseModel):
    query: str = Field(max_length=8000)
    explanation: str = Field(max_length=500)


async def generate_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    await deps.checkpoint("sql")
    mongo = deps.connection_type == ConnectionType.MONGODB
    system = SQL_SYSTEM.format(dialect_label=LABELS[deps.connection_type], form_rules=MONGO_FORM_RULES if mongo else SQL_FORM_RULES)
    user = tagged("schema", state.get("context", "")) + "\n" + tagged("question", state["question"])
    if state.get("last_error"):
        user += (
            f"\n\nYour previous query was:\n{state.get('query', '')}\nIt failed with: {state['last_error']}\n"
            "Write a corrected query."
        )
    out = await deps.llm.structured([SystemMessage(system), HumanMessage(user)], GeneratedQuery)
    return {"query": out.query.strip(), "explanation": out.explanation.strip()}


async def execute_node(state: AnalysisState, deps: AgentDeps) -> AnalysisState:
    await deps.checkpoint("execute")
    s = deps.settings
    attempts = state.get("attempts", 0) + 1
    try:
        refs = deps.guard.sensitive_refs(state["query"], deps.connection_type == ConnectionType.MONGODB)
        if refs:
            raise QueryRejected("The query references protected columns (" + ", ".join(refs) + "). Do not select, filter or group by them.")
        if deps.connection_type == ConnectionType.MONGODB:
            mq = parse_mongo_query(state["query"], deps.schema, s.query_max_rows)
            validated = mq.describe()
            result = await deps.connector.execute_mongo(mq, s.query_max_rows)
        else:
            vs = validate_sql(state["query"], deps.connector.dialect, deps.schema, s.query_max_rows, deps.extra_schemas)
            validated = vs.sql
            result = await deps.connector.execute_sql(vs.sql, s.query_max_rows)
    except QueryRejected as exc:
        log.info("generated query rejected (attempt %d): %s", attempts, exc.message)
        if attempts >= s.agent_max_sql_attempts:
            raise AnalysisFailed("QUERY_REJECTED", "A safe query could not be generated for this question.") from None
        await deps.emit("execute", "RETRY", "rejected")
        return {"attempts": attempts, "last_error": exc.message}
    except QueryFailed as exc:
        if exc.timed_out:
            raise AnalysisFailed("QUERY_TIMEOUT", "The query took too long and was stopped.", retryable=True) from None
        log.info("generated query failed (attempt %d)", attempts)
        if attempts >= s.agent_max_sql_attempts:
            raise AnalysisFailed("QUERY_FAILED", "The database could not run a query for this question.") from None
        await deps.emit("execute", "RETRY", "failed")
        return {"attempts": attempts, "last_error": exc.detail or "the database rejected the query"}
    rows, found = deps.guard.screen_result(result.columns, result.rows)
    result.rows = rows
    await deps.emit("execute", "DONE", f"{len(result.rows)} rows")
    return {
        "guardrails": merge(state.get("guardrails"), found),
        "attempts": attempts,
        "last_error": None,
        "validated_query": validated,
        "result": {"columns": result.columns, "rows": result.rows, "truncated": result.truncated, "elapsed_ms": round(result.elapsed_ms, 1)},
    }


def after_execute(state: AnalysisState) -> str:
    return "retry" if state.get("last_error") else "ok"
