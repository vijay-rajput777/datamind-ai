"""Per-request GraphQL context. Resolvers get services via this object, never globals."""

from redis.asyncio import Redis
from strawberry.fastapi import BaseContext
from starlette.requests import HTTPConnection

from app.core.config import Settings
from app.core.db import Database
from app.core.errors import AuthenticationError
from app.core.http import client_ip
from app.graphql.dataloaders import Loaders
from app.services.analysis_service import AnalysisService
from app.services.auth_service import AuthService, Principal
from app.services.connection_service import ConnectionService
from app.services.document_service import DocumentService
from app.services.search_service import DocumentSearchService


class Context(BaseContext):
    def __init__(self, conn: HTTPConnection) -> None:
        super().__init__()
        state = conn.app.state
        self.conn = conn
        self.settings: Settings = state.settings
        self.db: Database = state.db
        self.redis: Redis = state.redis
        self.auth = AuthService(self.db, self.redis, self.settings)
        self.connections = ConnectionService(
            self.db, self.redis, self.settings, state.vault, state.connector_registry, state.connector_manager,
            queue=state.queue, describer=state.describer,
        )
        self.analyses = AnalysisService(self.db, self.redis, self.settings, self.connections, state.llm, state.queue)
        self.documents = DocumentService(self.db, self.redis, self.settings, state.documents, state.queue)
        self.search = DocumentSearchService(self.db, self.redis, self.settings, state.documents)
        self.loaders = Loaders(self.db)
        self.ip = client_ip(conn, self.settings.trust_proxy_headers)
        self._principal: Principal | None = None
        self._resolved = False

    async def principal(self) -> Principal | None:
        """The authenticated caller, None if no credentials were sent.

        Raises AuthenticationError if credentials were sent but are invalid, so a bad
        token never silently degrades to anonymous access.
        """
        if self._resolved:
            return self._principal
        headers = self.conn.headers
        api_key = headers.get("x-api-key")
        authz = headers.get("authorization", "")
        if api_key:
            self._principal = await self.auth.authenticate_api_key(api_key.strip())
        elif authz:
            scheme, _, token = authz.partition(" ")
            if scheme.lower() != "bearer" or not token.strip():
                raise AuthenticationError("Malformed Authorization header")
            self._principal = await self.auth.authenticate_bearer(token.strip())
        self._resolved = True
        return self._principal

    async def require_principal(self) -> Principal:
        principal = await self.principal()
        if principal is None:
            raise AuthenticationError("Authentication required")
        return principal


async def get_context(conn: HTTPConnection) -> Context:
    return Context(conn)
