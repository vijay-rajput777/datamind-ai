"""Analysis lifecycle. The API side validates, rate-limits and enqueues; the runner executes the
LangGraph workflow in a worker (or inline in dev/tests) and records every step."""

import asyncio
import logging
import uuid
from datetime import UTC, datetime

from redis.asyncio import Redis

from app.ai.agents.common import AgentDeps, AnalysisCancelled, AnalysisFailed
from app.ai.llm.client import GroqClient
from app.ai.llm.errors import LLMError, LLMNotConfiguredError, llm_error
from app.ai.workflows.analysis import build_analysis_graph
from app.connectors.errors import ConnectorError
from app.connectors.types import ConnectionStatus, ConnectionType, SchemaMetadata
from app.core.config import Settings
from app.core.db import Database
from app.core.errors import ConflictError, DataMindError, NotFoundError, RateLimitedError, ValidationFailedError
from app.guardrails.guards import Guardrails, InputBlocked
from app.guardrails.types import Finding, merge
from app.core.events import analysis_channel, publish
from app.core.redis import FixedWindowLimiter
from app.models import Analysis, AnalysisStatus, AuditLog
from app.models.analysis import TERMINAL
from app.repositories.analyses import AnalysisRepository
from app.ai.agents.common import DocInfo
from app.models import Document, DocumentStatus
from app.rag.retriever import Retriever
from app.repositories.connections import ConnectionRepository
from app.repositories.documents import DocumentRepository
from app.repositories.users import AuditRepository
from app.services.auth_service import Principal
from app.services.connection_service import ConnectionService

log = logging.getLogger("datamind.analysis")


def cancel_key(analysis_id) -> str:
    return f"analysis:cancel:{analysis_id}"


def _now() -> datetime:
    return datetime.now(UTC)


class AnalysisService:
    def __init__(self, db: Database, redis: Redis, settings: Settings, connections: ConnectionService, llm: GroqClient, queue) -> None:
        self.db, self.redis, self.settings, self.connections, self.llm, self.queue = db, redis, settings, connections, llm, queue
        self.limiter = FixedWindowLimiter(redis)

    async def _resolve_documents(self, principal: Principal, document_ids: list[uuid.UUID] | None, all_documents: bool) -> list[Document]:
        limit = self.settings.rag_max_documents
        async with self.db.session() as s:
            repo = DocumentRepository(s)
            if all_documents:
                docs = [d for d in await repo.list_owned(principal.user_id, DocumentStatus.READY.value, 0, limit)]
            elif document_ids:
                ids = list(dict.fromkeys(document_ids))
                if len(ids) > limit:
                    raise ValidationFailedError(f"At most {limit} documents can be searched at once", field="documentIds")
                docs = await repo.get_many_owned(principal.user_id, ids)
                if len(docs) != len(ids):
                    raise NotFoundError("Document not found")  # same answer for missing and other users' documents
                if any(d.status != DocumentStatus.READY.value for d in docs):
                    raise ConflictError("A selected document is not ready yet", code="DOCUMENT_NOT_READY")
            else:
                docs = []
        return docs

    async def ask(
        self,
        principal: Principal,
        connection_id: uuid.UUID | None,
        question: str,
        ip: str | None = None,
        document_ids: list[uuid.UUID] | None = None,
        all_documents: bool = False,
    ) -> Analysis:
        question = "\n".join(line.rstrip() for line in question.strip().splitlines())
        if not question or len(question) > self.settings.max_question_chars or any(ord(c) < 32 and c not in "\n\t" for c in question):
            raise ValidationFailedError(
                f"`question` must be 1-{self.settings.max_question_chars} printable characters", field="question"
            )
        guard_findings: list = []
        try:
            guard_findings = Guardrails(self.settings).check_question(question)
        except InputBlocked as exc:
            async with self.db.session() as s:
                AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="guardrail.block", resource="input:" + ",".join(exc.extensions.get("rules", [])), ip=ip))
                await s.commit()
            raise
        if not self.llm.configured:
            raise llm_error(LLMNotConfiguredError)
        if connection_id is None and not document_ids and not all_documents:
            raise ValidationFailedError("Provide `connectionId` and/or `documentIds` (or `allDocuments`)", field="connectionId")
        if connection_id is not None:
            conn = await self.connections.get(principal, connection_id)  # NOT_FOUND for other users' connections
            if conn.revoked_at is not None or conn.status == ConnectionStatus.REVOKED.value:
                raise ConflictError("This connection has been revoked", code="CONNECTION_REVOKED")
        docs = await self._resolve_documents(principal, document_ids, all_documents)
        if connection_id is None and not docs:
            raise NotFoundError("You have no ready documents to search")

        res = await self.limiter.hit(f"analyses:{principal.user_id}", self.settings.analyses_per_hour, 3600)
        if not res.allowed:
            raise RateLimitedError("Too many questions, try again later", retry_after=res.retry_after)
        analysis = Analysis(
            id=uuid.uuid4(), owner_id=principal.user_id, connection_id=connection_id, question=question,
            status=AnalysisStatus.PENDING.value, steps=[], attempts=0, model=self.settings.groq_model,
            document_ids=[str(d.id) for d in docs], guardrails=merge(None, guard_findings) or None,
        )
        async with self.db.session() as s:
            repo = AnalysisRepository(s)
            if await repo.active_count(principal.user_id) >= self.settings.max_concurrent_analyses:
                raise RateLimitedError("Too many analyses are already running. Wait for one to finish or cancel it.", retry_after=5)
            repo.add(analysis)
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="analysis.ask", resource=str(analysis.id), ip=ip))
            await s.commit()
        await self.queue.enqueue_analysis(analysis.id)
        return analysis

    async def get(self, principal: Principal, analysis_id: uuid.UUID) -> Analysis:
        async with self.db.session() as s:
            a = await AnalysisRepository(s).get_owned(principal.user_id, analysis_id)
        if a is None:
            raise NotFoundError("Analysis not found")
        return a

    async def history(self, principal: Principal, connection_id: uuid.UUID | None, offset: int, limit: int) -> tuple[list[Analysis], int]:
        async with self.db.session() as s:
            repo = AnalysisRepository(s)
            return await repo.list_owned(principal.user_id, connection_id, offset, limit), await repo.count(principal.user_id, connection_id)

    async def cancel(self, principal: Principal, analysis_id: uuid.UUID, ip: str | None = None) -> Analysis:
        async with self.db.session() as s:
            repo = AnalysisRepository(s)
            a = await repo.get_owned(principal.user_id, analysis_id)
            if a is None:
                raise NotFoundError("Analysis not found")
            if a.status in {t.value for t in TERMINAL}:
                return a  # idempotent
            await self.redis.set(cancel_key(a.id), "1", ex=3600)  # the running workflow stops at its next checkpoint
            a.status = AnalysisStatus.CANCELLED.value
            a.finished_at = _now()
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="analysis.cancel", resource=str(a.id), ip=ip))
            await s.commit()
        await publish(self.redis, analysis_channel(analysis_id), {"analysisId": str(analysis_id), "status": "CANCELLED", "step": None})
        return a


class AnalysisRunner:
    """Executes one queued analysis. Never raises for workflow failures: they are recorded on the row."""

    def __init__(
        self, db: Database, redis: Redis, settings: Settings, connections: ConnectionService, llm: GroqClient, retriever: Retriever | None = None
    ) -> None:
        self.db, self.redis, self.settings, self.connections, self.llm, self.retriever = db, redis, settings, connections, llm, retriever

    async def _update(self, analysis_id: uuid.UUID, fn) -> bool:
        """Apply `fn` unless the analysis is already cancelled/terminal. Returns False if it was skipped."""
        async with self.db.session() as s:
            a = await AnalysisRepository(s).get(analysis_id)
            if a is None or a.status == AnalysisStatus.CANCELLED.value:
                return False
            fn(a)
            await s.commit()
            return True

    async def _emit(self, analysis_id: uuid.UUID, step: str, status: str, detail: str | None) -> None:
        entry = {"step": step, "status": status, "detail": detail, "at": _now().isoformat()}
        await self._update(analysis_id, lambda a: setattr(a, "steps", [*a.steps, entry]))
        await publish(self.redis, analysis_channel(analysis_id), {"analysisId": str(analysis_id), **entry})

    async def _fail(self, analysis_id: uuid.UUID, code: str, message: str) -> None:
        def apply(a: Analysis) -> None:
            a.status, a.error_code, a.error_message, a.finished_at = AnalysisStatus.FAILED.value, code, message[:300], _now()

        if await self._update(analysis_id, apply):
            await publish(self.redis, analysis_channel(analysis_id), {"analysisId": str(analysis_id), "status": "FAILED", "step": None, "code": code})

    async def run(self, analysis_id: uuid.UUID) -> None:
        async with self.db.session() as s:
            a = await AnalysisRepository(s).get(analysis_id)
            if a is None or a.status != AnalysisStatus.PENDING.value:
                return  # cancelled while queued, or a duplicate delivery
            a.status, a.started_at = AnalysisStatus.RUNNING.value, _now()
            owner_id, connection_id, question, doc_ids = a.owner_id, a.connection_id, a.question, list(a.document_ids or [])
            await s.commit()
        await publish(self.redis, analysis_channel(analysis_id), {"analysisId": str(analysis_id), "status": "RUNNING", "step": None})

        async def emit(step: str, status: str, detail: str | None) -> None:
            await self._emit(analysis_id, step, status, detail)

        async def is_cancelled() -> bool:
            return bool(await self.redis.exists(cancel_key(analysis_id)))

        try:
            deps = AgentDeps(settings=self.settings, llm=self.llm, emit=emit, is_cancelled=is_cancelled, owner_id=owner_id, retriever=self.retriever)
            if connection_id is not None:
                async with self.db.session() as s:
                    conn = await ConnectionRepository(s).get_owned(owner_id, connection_id)
                    snap = await ConnectionRepository(s).get_snapshot(connection_id)
                if conn is None or snap is None:
                    raise AnalysisFailed("CONNECTION_UNAVAILABLE", "The database connection is no longer available.")
                try:
                    deps.connector = await self.connections.connector_for(conn)
                except ConflictError:
                    raise AnalysisFailed("CONNECTION_REVOKED", "This connection has been revoked.") from None
                except ConnectorError as err:
                    raise AnalysisFailed("CONNECTION_FAILED", err.public_message, retryable=True) from None
                deps.connection_type = ConnectionType(conn.type)
                deps.schema = SchemaMetadata.from_dict(snap.metadata_json)
                deps.table_descriptions = snap.table_descriptions or {}
                deps.overview = snap.ai_description
                deps.extra_schemas = {conn.database}
            if doc_ids:
                # Re-checked at run time: documents may have been deleted or re-indexed since the question was asked.
                async with self.db.session() as s:
                    rows = await DocumentRepository(s).get_many_owned(owner_id, [uuid.UUID(d) for d in doc_ids])
                deps.documents = [DocInfo(str(d.id), d.filename) for d in rows if d.status == DocumentStatus.READY.value]
            if not deps.has_database and not deps.has_documents:
                raise AnalysisFailed("NO_SOURCES", "None of the selected sources are available any more.")
            final = await asyncio.wait_for(
                build_analysis_graph(deps).ainvoke({"question": question, "attempts": 0}),
                timeout=self.settings.analysis_timeout_seconds,
            )
            await self._complete(analysis_id, final)
        except AnalysisCancelled:
            await self._update(analysis_id, lambda a: None)  # row already CANCELLED by cancel()
        except AnalysisFailed as exc:
            await self._fail(analysis_id, exc.code, exc.message)
        except LLMError as exc:
            await self._fail(analysis_id, exc.extensions["code"], exc.message)
        except TimeoutError:
            await self._fail(analysis_id, "ANALYSIS_TIMEOUT", "The analysis took too long and was stopped.")
        except DataMindError as exc:
            await self._fail(analysis_id, exc.extensions.get("code", "ERROR"), exc.message)
        except asyncio.CancelledError:
            await self._fail(analysis_id, "INTERRUPTED", "The analysis was interrupted. Please ask again.")
            raise
        except Exception:  # noqa: BLE001
            log.exception("analysis %s crashed", analysis_id)
            await self._fail(analysis_id, "INTERNAL", "The analysis failed unexpectedly.")

    async def _complete(self, analysis_id: uuid.UUID, final: dict) -> None:
        stored = self.settings.analysis_rows_stored
        result = final.get("result")
        packed = None
        if result is not None:
            packed = {
                "columns": result["columns"],
                "rows": result["rows"][:stored],
                "truncated": bool(result["truncated"]) or len(result["rows"]) > stored,
                "rowCount": len(result["rows"]),
                "elapsedMs": result.get("elapsed_ms"),
            }

        answer, out_findings = Guardrails(self.settings).screen_answer(final.get("answer") or "", result, final.get("question", ""))
        final = {**final, "answer": answer or final.get("answer")}

        def apply(a: Analysis) -> None:
            earlier = [Finding(**d) for d in final.get("guardrails", [])]
            a.guardrails = merge(merge(a.guardrails, earlier), out_findings) or None
            a.status, a.finished_at = AnalysisStatus.COMPLETED.value, _now()
            a.route, a.answer, a.attempts = final.get("route"), final.get("answer"), final.get("attempts", 0)
            a.generated_query, a.explanation, a.result = final.get("validated_query"), final.get("explanation"), packed
            a.citations = final.get("citations") or None

        if await self._update(analysis_id, apply):
            await publish(self.redis, analysis_channel(analysis_id), {"analysisId": str(analysis_id), "status": "COMPLETED", "step": None})
