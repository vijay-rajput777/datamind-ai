"""ARQ worker. Run with:  arq app.workers.worker.WorkerSettings"""

import logging
import uuid

from arq import cron
from arq.connections import RedisSettings

from app.ai.llm.client import GroqClient
from app.ai.schema_describer import SchemaDescriber
from app.connectors.manager import ConnectorManager
from app.connectors.registry import ConnectorRegistry
from app.core.config import get_settings
from app.core.crypto import SecretVault
from app.core.db import Database
from app.core.logging import configure_logging
from app.core.redis import create_redis
from app.documents.resources import DocumentResources
from app.rag.retriever import Retriever
from app.services.analysis_service import AnalysisRunner
from app.services.connection_service import ConnectionService
from app.services.document_service import DocumentService

logger = logging.getLogger("datamind.worker")
_settings = get_settings()


async def startup(ctx: dict) -> None:
    configure_logging(_settings.log_level)
    ctx["db"] = Database(_settings)
    ctx["redis"] = create_redis(_settings)
    ctx["resources"] = DocumentResources(_settings)
    resources: DocumentResources = ctx["resources"]
    _ = resources.embed_model  # load the model now so the first job is not slow
    ctx["pipeline"] = resources.pipeline(ctx["db"], ctx["redis"])
    llm = GroqClient(_settings)
    ctx["describer"] = SchemaDescriber(_settings, llm, ctx["db"])
    ctx["manager"] = ConnectorManager(_settings.max_cached_connectors, _settings.connector_idle_seconds)
    connections = ConnectionService(
        ctx["db"], ctx["redis"], _settings, SecretVault(_settings.encryption_keys.get_secret_value()), ConnectorRegistry(), ctx["manager"]
    )
    ctx["analysis_runner"] = AnalysisRunner(ctx["db"], ctx["redis"], _settings, connections, llm, Retriever(resources, _settings))


async def shutdown(ctx: dict) -> None:
    await ctx["manager"].close_all()
    await ctx["redis"].aclose()
    await ctx["db"].dispose()


async def process_document(ctx: dict, document_id: str) -> None:
    await ctx["pipeline"].run(uuid.UUID(document_id))


async def describe_schema(ctx: dict, connection_id: str) -> str:
    return await ctx["describer"].run_for_connection(uuid.UUID(connection_id))


async def run_analysis(ctx: dict, analysis_id: str) -> None:
    await ctx["analysis_runner"].run(uuid.UUID(analysis_id))


async def purge_expired_documents(ctx: dict) -> int:
    service = DocumentService(ctx["db"], ctx["redis"], _settings, ctx["resources"], queue=None)  # type: ignore[arg-type]
    removed = await service.purge_expired()
    if removed:
        logger.info("Retention purge removed %d document(s)", removed)
    return removed


class WorkerSettings:
    functions = [process_document, describe_schema, run_analysis]
    cron_jobs = [cron(purge_expired_documents, hour={3}, minute={0})]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(_settings.redis_url)
    max_jobs = 2  # embedding is CPU bound
    job_timeout = 900
    max_tries = 1  # the pipeline records failures itself; retries are explicit via reindexDocument
