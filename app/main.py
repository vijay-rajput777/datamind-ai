from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from redis.asyncio import Redis
from strawberry.fastapi import GraphQLRouter

from app.api.health import router as health_router
from app.api.middleware import BodyLimitMiddleware, RateLimitMiddleware, RequestIdMiddleware, SecurityHeadersMiddleware
from app.ai.llm.client import GroqClient
from app.ai.schema_describer import SchemaDescriber
from app.connectors.manager import ConnectorManager
from app.connectors.registry import ConnectorRegistry
from app.core.config import Settings, get_settings
from app.core.crypto import SecretVault
from app.core.db import Database
from app.core.logging import configure_logging
from app.core.redis import create_redis
from app.documents.resources import DocumentResources
from app.rag.retriever import Retriever
from app.services.analysis_service import AnalysisRunner
from app.services.connection_service import ConnectionService
from app.workers.queue import ArqQueue, InlineQueue
from app.graphql.context import get_context
from app.graphql.schema import build_schema


def create_app(
    settings: Settings | None = None, redis: Redis | None = None, embed_model=None, vector_store=None, llm: GroqClient | None = None
) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.settings = settings
        app.state.db = Database(settings)
        app.state.redis = redis or create_redis(settings)
        app.state.vault = SecretVault(settings.encryption_keys.get_secret_value())
        app.state.connector_registry = ConnectorRegistry()
        app.state.connector_manager = ConnectorManager(settings.max_cached_connectors, settings.connector_idle_seconds)
        app.state.llm = llm or GroqClient(settings)
        app.state.describer = SchemaDescriber(settings, app.state.llm, app.state.db)
        resources = DocumentResources(settings, embed_model, vector_store)
        app.state.documents = resources
        runner_connections = ConnectionService(
            app.state.db, app.state.redis, settings, app.state.vault, app.state.connector_registry, app.state.connector_manager
        )
        app.state.analysis_runner = AnalysisRunner(app.state.db, app.state.redis, settings, runner_connections, app.state.llm, Retriever(resources, settings))
        if settings.queue_backend == "inline":
            pipeline = resources.pipeline(app.state.db, app.state.redis)
            app.state.queue = InlineQueue(pipeline.run, app.state.describer.run_for_connection, app.state.analysis_runner.run)
        else:
            app.state.queue = ArqQueue(settings)
        try:
            yield
        finally:
            await app.state.queue.close()
            await app.state.llm.aclose()
            await app.state.connector_manager.close_all()
            await app.state.redis.aclose()
            await app.state.db.dispose()

    app = FastAPI(
        title="DataMind AI",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None,
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    graphql_app = GraphQLRouter(
        build_schema(settings),
        context_getter=get_context,
        graphql_ide="graphiql" if settings.graphql_ide else None,
        multipart_uploads_enabled=True,  # GraphQL multipart request spec; auth is by header, not cookie, so no CSRF surface
    )
    app.include_router(graphql_app, prefix="/graphql")
    app.include_router(health_router)

    # Added last = outermost. Request id wraps everything so rejections are also correlated.
    if settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_origins,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["authorization", "content-type", "x-api-key", "x-request-id"],
        )
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestIdMiddleware)
    return app


def app_factory() -> FastAPI:  # for `uvicorn app.main:app_factory --factory`
    return create_app()
