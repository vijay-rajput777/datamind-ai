from datetime import datetime

import strawberry
from strawberry.scalars import JSON

from app.graphql.types.common import PageInfo
from app.models import Analysis, AnalysisStatus

AnalysisStatusEnum = strawberry.enum(AnalysisStatus, name="AnalysisStatus")


@strawberry.type(description="One stage of the agent workflow.")
class AnalysisStep:
    step: str = strawberry.field(description="planner | database | sql | execute | response")
    status: str = strawberry.field(description="RUNNING | DONE | RETRY")
    detail: str | None
    at: datetime


@strawberry.type
class AnalysisResult:
    columns: list[str]
    rows: JSON = strawberry.field(description="Array of rows; each row aligns with `columns`. Capped by ANALYSIS_ROWS_STORED.")
    row_count: int = strawberry.field(description="Rows the query returned (capped by QUERY_MAX_ROWS), not only those stored.")
    truncated: bool
    elapsed_ms: float | None


@strawberry.type(description="A passage of one of your documents that the answer is based on.")
class Citation:
    document_id: strawberry.ID
    filename: str
    page: int | None
    chunk_index: int | None
    snippet: str
    score: float | None


@strawberry.type(description="Something a guardrail noticed or did. Never contains the sensitive text itself.")
class GuardrailFinding:
    stage: str = strawberry.field(description="input | retrieval | result | output")
    rule: str = strawberry.field(description="e.g. PROMPT_INJECTION, PII_EMAIL, SENSITIVE_COLUMN, SYSTEM_PROMPT_LEAK")
    action: str = strawberry.field(description="BLOCK | REDACT | DROP | FLAG")
    detail: str
    count: int


@strawberry.type
class AnalysisError:
    code: str
    message: str


@strawberry.type(description="A natural-language question and the agents' work on it.")
class AnalysisType:
    id: strawberry.ID
    connection_id: strawberry.ID | None = strawberry.field(description="Null when the question was about documents only.")
    document_ids: list[strawberry.ID] = strawberry.field(description="Documents that were in scope.")
    question: str
    status: AnalysisStatusEnum
    route: str | None = strawberry.field(description="database | schema | document | hybrid | clarify | unsupported")
    answer: str | None
    generated_query: str | None = strawberry.field(description="The validated, read-only query that was executed.")
    explanation: str | None
    result: AnalysisResult | None
    citations: list[Citation]
    guardrails: list[GuardrailFinding] = strawberry.field(description="Guardrail actions taken on this question, its data and its answer.")
    steps: list[AnalysisStep]
    attempts: int
    model: str | None
    error: AnalysisError | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def from_model(cls, a: Analysis) -> "AnalysisType":
        r = a.result
        return cls(
            id=strawberry.ID(str(a.id)),
            connection_id=strawberry.ID(str(a.connection_id)) if a.connection_id else None,
            document_ids=[strawberry.ID(d) for d in (a.document_ids or [])],
            question=a.question,
            status=AnalysisStatus(a.status),
            route=a.route,
            answer=a.answer,
            generated_query=a.generated_query,
            explanation=a.explanation,
            result=None if r is None else AnalysisResult(
                columns=r["columns"], rows=r["rows"], row_count=r["rowCount"], truncated=r["truncated"], elapsed_ms=r.get("elapsedMs")
            ),
            citations=[
                Citation(
                    document_id=strawberry.ID(c["documentId"]), filename=c["filename"], page=c.get("page"),
                    chunk_index=c.get("chunkIndex"), snippet=c["snippet"], score=c.get("score"),
                )
                for c in (a.citations or [])
            ],
            guardrails=[
                GuardrailFinding(stage=g["stage"], rule=g["rule"], action=g["action"], detail=g.get("detail", ""), count=g.get("count", 1))
                for g in (a.guardrails or [])
            ],
            steps=[
                AnalysisStep(step=s["step"], status=s["status"], detail=s.get("detail"), at=datetime.fromisoformat(s["at"]))
                for s in (a.steps or [])
            ],
            attempts=a.attempts,
            model=a.model,
            error=AnalysisError(code=a.error_code, message=a.error_message or "") if a.error_code else None,
            created_at=a.created_at,
            started_at=a.started_at,
            finished_at=a.finished_at,
        )


@strawberry.type
class AnalysisPage:
    items: list[AnalysisType]
    page_info: PageInfo
    total_count: int


@strawberry.input
class AskDataMindInput:
    connection_id: strawberry.ID | None = strawberry.field(default=None, description="Database to query. Optional if documents are given.")
    document_ids: list[strawberry.ID] | None = strawberry.field(default=None, description="Your READY documents to search (at most RAG_MAX_DOCUMENTS).")
    all_documents: bool = strawberry.field(default=False, description="Search all of your READY documents instead of listing ids.")
    question: str = strawberry.field(description="A question in plain language, up to MAX_QUESTION_CHARS characters.")
