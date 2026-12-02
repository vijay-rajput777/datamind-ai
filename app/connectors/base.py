"""Connector interface and the shared SQLAlchemy implementation of schema discovery."""

import asyncio
import time
from abc import ABC, abstractmethod

from sqlalchemy import inspect, text
from sqlalchemy.engine import Connection
from sqlalchemy.exc import DBAPIError
from sqlalchemy.engine.reflection import ObjectKind, ObjectScope
from sqlalchemy.ext.asyncio import AsyncEngine

from app.connectors.errors import to_connector_error, to_query_failed
from app.connectors.serialize import jsonable
from app.connectors.relationships import declared_relationships, infer_relationships
from app.connectors.types import (
    ColumnInfo,
    ConnectionParams,
    ForeignKeyInfo,
    PermissionReport,
    QueryResult,
    SchemaMetadata,
    TableInfo,
)
from app.core.config import Settings


class DatabaseConnector(ABC):
    """One connected external database. Implementations own their connection pool."""

    def __init__(self, params: ConnectionParams, settings: Settings) -> None:
        self.params = params
        self.settings = settings

    @abstractmethod
    async def ping(self) -> float:
        """Round-trip a trivial command. Returns latency in ms; raises ConnectorError."""

    @abstractmethod
    async def check_permissions(self) -> PermissionReport:
        """Report whether the account is read-only. Must never attempt a write."""

    @abstractmethod
    async def discover_schema(self) -> SchemaMetadata:
        """Read table/column/relationship metadata. Never reads row data."""

    dialect: str = ""  # sqlglot dialect name for relational connectors; "" for non-SQL

    async def execute_sql(self, sql: str, max_rows: int) -> QueryResult:
        """Run ONE already-validated read-only statement. Raises QueryFailed."""
        raise NotImplementedError

    async def execute_mongo(self, query, max_rows: int) -> QueryResult:
        raise NotImplementedError

    @abstractmethod
    async def close(self) -> None: ...


class SqlAlchemyConnector(DatabaseConnector):
    """Base for relational connectors; subclasses provide the engine and dialect specifics."""

    SYSTEM_SCHEMAS: frozenset[str] = frozenset()

    def __init__(self, params: ConnectionParams, settings: Settings) -> None:
        super().__init__(params, settings)
        self.engine: AsyncEngine = self._build_engine()

    @abstractmethod
    def _build_engine(self) -> AsyncEngine: ...

    def _schemas_to_inspect(self, insp) -> list[str | None]:
        return [s for s in insp.get_schema_names() if s not in self.SYSTEM_SCHEMAS]

    async def ping(self) -> float:
        started = time.perf_counter()
        try:
            async with self.engine.connect() as conn:
                await conn.execute(text("SELECT 1"))
        except Exception as exc:
            raise to_connector_error(exc) from None
        return (time.perf_counter() - started) * 1000

    async def execute_sql(self, sql: str, max_rows: int) -> QueryResult:
        started = time.perf_counter()
        timeout = self.settings.query_timeout_seconds + 5
        try:
            async with asyncio.timeout(timeout):
                async with self.engine.connect() as conn:
                    result = await conn.execute(text(sql))
                    columns = list(result.keys())
                    fetched = result.fetchmany(max_rows + 1)
                    await conn.rollback()  # nothing to keep; also guarantees no open transaction
        except Exception as exc:
            raise to_query_failed(exc) from None
        truncated = len(fetched) > max_rows
        rows = [[jsonable(v) for v in row] for row in fetched[:max_rows]]
        return QueryResult(columns, rows, truncated, (time.perf_counter() - started) * 1000)

    async def discover_schema(self) -> SchemaMetadata:
        try:
            async with self.engine.connect() as conn:
                return await conn.run_sync(self._discover)
        except Exception as exc:
            raise to_connector_error(exc) from None

    def _discover(self, conn: Connection) -> SchemaMetadata:
        insp = inspect(conn)
        limit = self.settings.schema_max_tables
        tables: list[TableInfo] = []
        truncated = False
        skipped: list[str] = []

        for schema in self._schemas_to_inspect(insp):
            views = set(insp.get_view_names(schema=schema))
            try:
                views |= set(insp.get_materialized_view_names(schema=schema))
            except NotImplementedError:
                pass
            columns, pks, fks, comments = self._reflect(insp, schema, skipped)

            for (sch, name), cols in sorted(columns.items(), key=lambda kv: kv[0][1]):
                if len(tables) >= limit:
                    truncated = True
                    break
                pk = list((pks.get((sch, name)) or {}).get("constrained_columns") or [])
                tables.append(
                    TableInfo(
                        schema=sch,
                        name=name,
                        kind="VIEW" if name in views else "TABLE",
                        primary_key=pk,
                        comment=(comments.get((sch, name)) or {}).get("text"),
                        columns=[
                            ColumnInfo(
                                name=c["name"],
                                type=_type_str(c["type"], conn),
                                nullable=bool(c.get("nullable", True)),
                                primary_key=c["name"] in pk,
                                default=None if c.get("default") is None else str(c["default"])[:200],
                                comment=c.get("comment"),
                            )
                            for c in cols
                        ],
                        foreign_keys=[
                            ForeignKeyInfo(
                                columns=list(fk["constrained_columns"]),
                                ref_schema=fk.get("referred_schema") or sch,
                                ref_table=fk["referred_table"],
                                ref_columns=list(fk["referred_columns"]),
                            )
                            for fk in (fks.get((sch, name)) or [])
                        ],
                    )
                )

        declared = declared_relationships(tables)
        return SchemaMetadata(tables, declared + infer_relationships(tables, declared), truncated, skipped)

    def _reflect(self, insp, schema, skipped: list[str]):
        """Bulk reflection; falls back to per-table reflection when one object is not readable
        (e.g. MySQL views need SHOW VIEW, which a plain SELECT-only account lacks)."""
        kw = dict(schema=schema, kind=ObjectKind.ANY, scope=ObjectScope.DEFAULT)
        try:
            columns = insp.get_multi_columns(**kw)
            pks = insp.get_multi_pk_constraint(**kw)
            fks = insp.get_multi_foreign_keys(**kw)
            try:
                comments = insp.get_multi_table_comment(**kw)
            except NotImplementedError:  # dialect has no comment support
                comments = {}
            return columns, pks, fks, comments
        except DBAPIError:
            pass
        columns, pks, fks, comments = {}, {}, {}, {}
        for name in sorted(insp.get_table_names(schema=schema) + insp.get_view_names(schema=schema)):
            key = (schema, name)
            try:
                columns[key] = insp.get_columns(name, schema=schema)
                pks[key] = insp.get_pk_constraint(name, schema=schema)
                fks[key] = insp.get_foreign_keys(name, schema=schema)
            except DBAPIError:
                fallback = self._fallback_columns(insp.bind, schema, name)
                if fallback is None:
                    skipped.append(name)
                    columns.pop(key, None)
                else:
                    columns[key] = fallback
            try:
                comments[key] = insp.get_table_comment(name, schema=schema)
            except (NotImplementedError, DBAPIError):
                pass
        return columns, pks, fks, comments

    def _fallback_columns(self, conn: Connection, schema: str | None, name: str) -> list[dict] | None:
        """Dialect hook: read column metadata another way when reflection is denied."""
        return None

    async def close(self) -> None:
        await self.engine.dispose()


def _type_str(type_, conn: Connection) -> str:
    try:
        return type_.compile(dialect=conn.dialect)
    except Exception:
        return str(type_) or "unknown"
