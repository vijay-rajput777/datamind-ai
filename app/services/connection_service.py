"""Lifecycle of external database connections: validate, encrypt, test, discover, revoke."""

import logging
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime

from redis.asyncio import Redis

from app.connectors.base import DatabaseConnector
from app.connectors.errors import ConnectorError, FailureKind, to_connector_error
from app.connectors.manager import ConnectorManager
from app.connectors.registry import ConnectorRegistry
from app.connectors.types import ConnectionParams, ConnectionStatus, ConnectionType, SchemaMetadata, SslMode
from app.core.config import Settings
from app.core.crypto import SecretVault
from app.core.db import Database
from app.core.errors import ConflictError, DataMindError, NotFoundError, RateLimitedError, ValidationFailedError
from app.core.redis import FixedWindowLimiter
from app.models import AuditLog, DbConnection
from app.repositories.connections import ConnectionRepository
from app.repositories.users import AuditRepository
from app.services.auth_service import Principal

logger = logging.getLogger("datamind.connections")

_RETRYABLE = {FailureKind.TIMEOUT, FailureKind.UNREACHABLE}


class ConnectionFailedError(DataMindError):
    code = "CONNECTION_FAILED"


class NotReadOnlyError(DataMindError):
    code = "NOT_READ_ONLY"


@dataclass
class ConnectionTestOutcome:
    success: bool
    message: str
    latency_ms: float | None
    read_only_verified: bool
    warnings: list[str] = field(default_factory=list)


@dataclass
class NewConnection:
    name: str
    type: ConnectionType
    host: str
    port: int
    database: str
    username: str
    password: str = field(repr=False)
    ssl_mode: SslMode = SslMode.REQUIRE
    auth_source: str | None = None


def _bounded(value: str, field_name: str, max_len: int) -> str:
    value = value.strip()
    if not value or len(value) > max_len or any(ord(c) < 32 for c in value):
        raise ValidationFailedError(f"`{field_name}` must be 1-{max_len} printable characters", field=field_name)
    return value


def _connection_error(err: ConnectorError) -> ConnectionFailedError:
    e = ConnectionFailedError(err.public_message, reason=err.kind.value)
    e.extensions["retryable"] = err.kind in _RETRYABLE
    return e


class ConnectionService:
    def __init__(
        self,
        db: Database,
        redis: Redis,
        settings: Settings,
        vault: SecretVault,
        registry: ConnectorRegistry,
        manager: ConnectorManager,
        queue=None,
        describer=None,
    ) -> None:
        self.db, self.settings, self.vault, self.registry, self.manager = db, settings, vault, registry, manager
        self.queue, self.describer = queue, describer
        self.limiter = FixedWindowLimiter(redis)

    # --- helpers ---------------------------------------------------------------

    async def _schedule_description(self, conn_id: uuid.UUID) -> None:
        """Best effort: a failure here must never fail the connection operation."""
        if self.queue is None or self.describer is None:
            return
        try:
            if await self.describer.mark_pending(conn_id):
                await self.queue.enqueue_schema_description(conn_id)
        except Exception:  # noqa: BLE001
                logger.warning("could not schedule schema description for %s", conn_id, exc_info=True)

    async def regenerate_description(self, principal: Principal, conn_id: uuid.UUID) -> None:
        async with self.db.session() as s:
            await self._owned(ConnectionRepository(s), principal, conn_id)
        if self.describer is None or not self.describer.enabled:
            raise ValidationFailedError("AI schema descriptions are not enabled on this server")
        await self._throttle(principal)
        await self._schedule_description(conn_id)


    async def _throttle(self, principal: Principal) -> None:
        # Connecting makes the server open outbound sockets: cap it so it cannot be used as a scanner.
        res = await self.limiter.hit(f"connops:{principal.user_id}", self.settings.connection_ops_per_10_min, 600)
        if not res.allowed:
            raise RateLimitedError("Too many connection attempts, try again later", retry_after=res.retry_after)

    async def _owned(self, repo: ConnectionRepository, principal: Principal, conn_id: uuid.UUID) -> DbConnection:
        conn = await repo.get_owned(principal.user_id, conn_id)
        if conn is None:
            raise NotFoundError("Connection not found")
        return conn

    def _params_for(self, conn: DbConnection) -> ConnectionParams:
        if conn.revoked_at is not None or conn.encrypted_secret is None:
            raise ConflictError("This connection has been revoked", code="CONNECTION_REVOKED")
        secret = self.vault.decrypt(conn.id, conn.encrypted_secret)
        return ConnectionParams(
            type=ConnectionType(conn.type),
            host=conn.host,
            port=conn.port,
            database=conn.database,
            username=conn.username,
            password=secret["password"],
            ssl_mode=SslMode(conn.ssl_mode),
            auth_source=conn.auth_source,
        )

    async def _live_connector(self, conn: DbConnection) -> DatabaseConnector:
        params = self._params_for(conn)

        async def factory() -> DatabaseConnector:
            return self.registry.create(params, self.settings)

        return await self.manager.get(conn.id, factory)

    async def connector_for(self, conn: DbConnection) -> DatabaseConnector:
        """A pooled live connector for an owned, non-revoked connection (used by the analysis runner)."""
        return await self._live_connector(conn)

    def _check_policy(self, report) -> None:
        if self.settings.require_read_only_accounts and not report.read_only:
            raise NotReadOnlyError(
                "This database account is not read-only. Create a read-only account and use it instead.",
                warnings=report.warnings,
            )

    # --- create ------------------------------------------------------------------

    async def create(self, principal: Principal, data: NewConnection, ip: str | None = None) -> DbConnection:
        name = _bounded(data.name, "name", 100)
        host = _bounded(data.host, "host", 253)
        database = _bounded(data.database, "database", 128)
        username = _bounded(data.username, "username", 128)
        if not 1 <= len(data.password) <= 512:
            raise ValidationFailedError("`password` must be 1-512 characters", field="password")
        if not 1 <= data.port <= 65535:
            raise ValidationFailedError("`port` must be between 1 and 65535", field="port")
        auth_source = _bounded(data.auth_source, "authSource", 128) if data.auth_source else None

        async with self.db.session() as s:
            repo = ConnectionRepository(s)
            if await repo.count(principal.user_id) >= self.settings.max_connections_per_user:
                raise ConflictError("Connection limit reached", code="CONNECTION_LIMIT")
            if await repo.name_exists(principal.user_id, name):
                raise ConflictError("You already have a connection with this name", code="NAME_TAKEN")
        await self._throttle(principal)

        params = ConnectionParams(
            data.type, host, data.port, database, username, data.password, data.ssl_mode, auth_source
        )
        connector = self.registry.create(params, self.settings)
        try:
            await connector.ping()
            report = await connector.check_permissions()
            self._check_policy(report)
            metadata = await connector.discover_schema()
        except ConnectorError as err:
            await connector.close()
            raise _connection_error(err) from None
        except BaseException as exc:
            await connector.close()
            if isinstance(exc, DataMindError):
                raise
            logger.error("Unexpected failure while creating connection", exc_info=exc)
            raise _connection_error(to_connector_error(exc)) from None

        conn_id = uuid.uuid4()
        now = datetime.now(UTC)
        record = DbConnection(
            id=conn_id,
            owner_id=principal.user_id,
            name=name,
            type=data.type.value,
            host=host,
            port=data.port,
            database=database,
            username=username,
            ssl_mode=data.ssl_mode.value,
            auth_source=auth_source,
            encrypted_secret=self.vault.encrypt(conn_id, {"password": data.password}),
            status=ConnectionStatus.ACTIVE.value,
            read_only_verified=report.read_only,
            last_tested_at=now,
            schema_discovered_at=now,
        )
        async with self.db.session() as s:
            repo = ConnectionRepository(s)
            repo.add(record)
            await s.flush()  # the connection row must exist before its snapshot (FK)
            await repo.save_snapshot(conn_id, metadata.to_dict())
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="connection.create", resource=str(conn_id), ip=ip))
            await s.commit()
        await self.manager.put(conn_id, connector)  # keep the verified pool for later queries
        await self._schedule_description(conn_id)
        return record

    # --- test / refresh -----------------------------------------------------------

    async def test(self, principal: Principal, conn_id: uuid.UUID) -> ConnectionTestOutcome:
        async with self.db.session() as s:
            conn = await self._owned(ConnectionRepository(s), principal, conn_id)
            self._params_for(conn)  # raises if revoked
        await self._throttle(principal)

        result: ConnectionTestOutcome
        try:
            connector = await self._live_connector(conn)
            latency = await connector.ping()
            report = await connector.check_permissions()
            ok = report.read_only or not self.settings.require_read_only_accounts
            message = "Connection successful." if ok else "Connected, but the account is not read-only."
            result = ConnectionTestOutcome(ok, message, latency, report.read_only, report.warnings)
        except ConnectorError as err:
            await self.manager.evict(conn_id)
            result = ConnectionTestOutcome(False, err.public_message, None, False)
        except Exception as exc:
            await self.manager.evict(conn_id)
            logger.error("Unexpected connection test failure", exc_info=exc)
            result = ConnectionTestOutcome(False, to_connector_error(exc).public_message, None, False)

        async with self.db.session() as s:
            fresh = await ConnectionRepository(s).get_owned(principal.user_id, conn_id)
            if fresh is not None and fresh.revoked_at is None:
                fresh.last_tested_at = datetime.now(UTC)
                fresh.status = (ConnectionStatus.ACTIVE if result.success else ConnectionStatus.FAILED).value
                fresh.last_error = None if result.success else result.message[:255]
                fresh.read_only_verified = result.read_only_verified
                await s.commit()
        return result

    async def refresh_schema(self, principal: Principal, conn_id: uuid.UUID, ip: str | None = None) -> DbConnection:
        async with self.db.session() as s:
            conn = await self._owned(ConnectionRepository(s), principal, conn_id)
        await self._throttle(principal)
        try:
            connector = await self._live_connector(conn)
            metadata = await connector.discover_schema()
        except ConnectorError as err:
            await self.manager.evict(conn_id)
            raise _connection_error(err) from None
        async with self.db.session() as s:
            repo = ConnectionRepository(s)
            conn = await self._owned(repo, principal, conn_id)
            await repo.save_snapshot(conn_id, metadata.to_dict())
            conn.schema_discovered_at = datetime.now(UTC)
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="connection.refresh_schema", resource=str(conn_id), ip=ip))
            await s.commit()
        await self._schedule_description(conn_id)
        return conn

    # --- revoke / delete ----------------------------------------------------------

    async def revoke(self, principal: Principal, conn_id: uuid.UUID, ip: str | None = None) -> DbConnection:
        """Stop all use of the credentials but keep the record and its metadata."""
        async with self.db.session() as s:
            conn = await self._owned(ConnectionRepository(s), principal, conn_id)
            conn.encrypted_secret = None
            conn.revoked_at = datetime.now(UTC)
            conn.status = ConnectionStatus.REVOKED.value
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="connection.revoke", resource=str(conn_id), ip=ip))
            await s.commit()
        await self.manager.evict(conn_id)
        return conn

    async def delete(self, principal: Principal, conn_id: uuid.UUID, ip: str | None = None) -> bool:
        async with self.db.session() as s:
            repo = ConnectionRepository(s)
            conn = await self._owned(repo, principal, conn_id)
            await repo.delete(conn)
            AuditRepository(s).add(AuditLog(user_id=principal.user_id, action="connection.delete", resource=str(conn_id), ip=ip))
            await s.commit()
        await self.manager.evict(conn_id)
        return True

    # --- reads (from stored metadata; the external DB is not contacted) ----------

    async def get(self, principal: Principal, conn_id: uuid.UUID) -> DbConnection:
        async with self.db.session() as s:
            return await self._owned(ConnectionRepository(s), principal, conn_id)

    async def list(self, principal: Principal, offset: int, limit: int) -> tuple[list[DbConnection], int]:
        async with self.db.session() as s:
            repo = ConnectionRepository(s)
            return await repo.list_owned(principal.user_id, offset, limit), await repo.count(principal.user_id)

    async def get_schema(self, principal: Principal, conn_id: uuid.UUID):
        """Returns (snapshot row, parsed metadata)."""
        async with self.db.session() as s:
            repo = ConnectionRepository(s)
            await self._owned(repo, principal, conn_id)
            snap = await repo.get_snapshot(conn_id)
        if snap is None:
            raise NotFoundError("No schema has been discovered for this connection")
        return snap, SchemaMetadata.from_dict(snap.metadata_json)
