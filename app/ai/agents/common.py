"""Shared dependencies and state for the analysis agents."""

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, TypedDict

from app.ai.llm.client import GroqClient
from app.connectors.base import DatabaseConnector
from app.connectors.types import ConnectionType, SchemaMetadata
from app.core.config import Settings
from app.guardrails.guards import Guardrails
from app.rag.retriever import Retriever


class AnalysisCancelled(Exception):
    pass


class AnalysisFailed(Exception):
    """A workflow failure with a stable, client-safe code and message."""

    def __init__(self, code: str, message: str, retryable: bool = False) -> None:
        super().__init__(code)
        self.code, self.message, self.retryable = code, message, retryable


@dataclass(frozen=True)
class DocInfo:
    id: str
    filename: str


@dataclass
class AgentDeps:
    settings: Settings
    llm: GroqClient
    emit: Callable[[str, str, str | None], Awaitable[None]]  # (step, status, detail)
    is_cancelled: Callable[[], Awaitable[bool]]
    # database side (None when the question is about documents only)
    connector: DatabaseConnector | None = None
    connection_type: ConnectionType | None = None
    schema: SchemaMetadata = field(default_factory=SchemaMetadata)
    table_descriptions: dict[str, str] = field(default_factory=dict)
    overview: str | None = None
    extra_schemas: set[str] = field(default_factory=set)
    # document side (empty when no documents are in scope)
    owner_id: uuid.UUID | None = None
    documents: list[DocInfo] = field(default_factory=list)
    retriever: Retriever | None = None

    @property
    def guard(self) -> Guardrails:
        return Guardrails(self.settings)

    @property
    def has_database(self) -> bool:
        return self.connector is not None

    @property
    def has_documents(self) -> bool:
        return bool(self.documents) and self.retriever is not None

    async def checkpoint(self, step: str) -> None:
        """Called at the start of every node: cooperative cancellation + progress."""
        if await self.is_cancelled():
            raise AnalysisCancelled()
        await self.emit(step, "RUNNING", None)


class AnalysisState(TypedDict, total=False):
    question: str
    route: str
    clarification: str | None
    plan_reasoning: str
    context: str
    query: str
    explanation: str
    validated_query: str
    result: dict[str, Any]
    passages: list[Any]
    citations: list[dict[str, Any]]
    attempts: int
    last_error: str | None
    answer: str
    guardrails: list[dict[str, Any]]
