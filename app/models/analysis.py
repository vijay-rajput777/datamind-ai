import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, CreatedAtMixin, IdMixin
from app.models.connection import JsonType


class AnalysisStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL = {AnalysisStatus.COMPLETED, AnalysisStatus.FAILED, AnalysisStatus.CANCELLED}


class Analysis(IdMixin, CreatedAtMixin, Base):
    """One natural-language question against one connected database, and everything the agents did."""

    __tablename__ = "analyses"

    owner_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    connection_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("db_connections.id", ondelete="CASCADE"), index=True, nullable=True)
    document_ids: Mapped[list | None] = mapped_column(JsonType, nullable=True)  # documents in scope (ids)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    route: Mapped[str | None] = mapped_column(String(16), nullable=True)
    generated_query: Mapped[str | None] = mapped_column(Text, nullable=True)  # the validated query that actually ran
    explanation: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict | None] = mapped_column(JsonType, nullable=True)  # {columns, rows, truncated, rowCount}
    answer: Mapped[str | None] = mapped_column(Text, nullable=True)
    guardrails: Mapped[list | None] = mapped_column(JsonType, nullable=True)  # what the guardrails flagged, redacted or blocked
    citations: Mapped[list | None] = mapped_column(JsonType, nullable=True)  # passages the answer is grounded in
    steps: Mapped[list] = mapped_column(JsonType, nullable=False, default=list)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    error_code: Mapped[str | None] = mapped_column(String(40), nullable=True)
    error_message: Mapped[str | None] = mapped_column(String(300), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
