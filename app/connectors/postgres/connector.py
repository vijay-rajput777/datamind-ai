import asyncpg
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.connectors.base import SqlAlchemyConnector
from app.connectors.errors import to_connector_error
from app.connectors.ssrf import resolve_target
from app.connectors.tls import connect_host, ssl_context
from app.connectors.types import PermissionReport

# Superuser or write/DDL capability anywhere outside system schemas disqualifies the account.
_PERMISSION_SQL = text(
    """
    SELECT
      COALESCE((SELECT rolsuper FROM pg_roles WHERE rolname = current_user), false) AS is_super,
      EXISTS (
        SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE c.relkind IN ('r', 'p')
          AND n.nspname NOT IN ('pg_catalog', 'information_schema')
          AND left(n.nspname, 3) <> 'pg_'
          AND (has_table_privilege(c.oid, 'INSERT') OR has_table_privilege(c.oid, 'UPDATE')
               OR has_table_privilege(c.oid, 'DELETE') OR has_table_privilege(c.oid, 'TRUNCATE'))
      ) AS can_write,
      EXISTS (
        SELECT 1 FROM pg_namespace n
        WHERE n.nspname NOT IN ('pg_catalog', 'information_schema') AND left(n.nspname, 3) <> 'pg_'
          AND has_schema_privilege(n.oid, 'CREATE')
      ) AS can_create
    """
)


class PostgresConnector(SqlAlchemyConnector):
    dialect = "postgres"
    SYSTEM_SCHEMAS = frozenset({"information_schema", "pg_catalog"})

    def _schemas_to_inspect(self, insp):
        return [s for s in super()._schemas_to_inspect(insp) if not s.startswith(("pg_toast", "pg_temp"))]

    def _build_engine(self) -> AsyncEngine:
        p, s = self.params, self.settings

        async def creator():
            target = await resolve_target(p.host, p.port, s)  # re-validated on every new physical connection
            return await asyncpg.connect(
                host=connect_host(p.ssl_mode, target.host, target.ip),
                port=target.port,
                user=p.username,
                password=p.password,
                database=p.database,
                ssl=ssl_context(p.ssl_mode) or False,
                timeout=s.connect_timeout_seconds,
                command_timeout=s.query_timeout_seconds + 5,
                server_settings={
                    "default_transaction_read_only": "on",
                    "statement_timeout": str(s.query_timeout_seconds * 1000),
                    "idle_in_transaction_session_timeout": "60000",
                    "application_name": "datamind",
                },
            )

        return create_async_engine(
            "postgresql+asyncpg://",
            async_creator=creator,
            pool_size=s.remote_pool_size,
            max_overflow=0,
            pool_pre_ping=True,
            pool_recycle=900,
            pool_timeout=s.connect_timeout_seconds,
        )

    async def check_permissions(self) -> PermissionReport:
        try:
            async with self.engine.connect() as conn:
                row = (await conn.execute(_PERMISSION_SQL)).one()
        except Exception as exc:
            raise to_connector_error(exc) from None
        warnings = []
        if row.is_super:
            warnings.append("The account is a superuser.")
        if row.can_write:
            warnings.append("The account can modify data in at least one table.")
        if row.can_create:
            warnings.append("The account can create objects in at least one schema.")
        return PermissionReport(read_only=not warnings, warnings=warnings)
