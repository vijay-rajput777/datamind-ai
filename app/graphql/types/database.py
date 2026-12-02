from datetime import datetime

import strawberry
from strawberry.types import Info

from app.connectors.types import (
    ColumnInfo,
    ConnectionStatus,
    ConnectionType,
    ForeignKeyInfo,
    Relationship,
    SslMode,
    TableInfo,
)
from app.graphql.types.common import PageInfo
from app.models import DbConnection, SchemaSnapshot
from app.services.connection_service import ConnectionTestOutcome

ConnectionTypeEnum = strawberry.enum(ConnectionType, name="ConnectionType")
ConnectionStatusEnum = strawberry.enum(ConnectionStatus, name="ConnectionStatus")
SslModeEnum = strawberry.enum(SslMode, name="SslMode", description="REQUIRE encrypts without verifying the certificate.")


@strawberry.input
class CreateDatabaseConnectionInput:
    name: str
    type: ConnectionTypeEnum
    host: str
    port: int
    database: str
    username: str = strawberry.field(description="Use a read-only account.")
    password: str = strawberry.field(description="Encrypted at rest. Never returned by the API.")
    ssl_mode: SslModeEnum = SslMode.REQUIRE
    auth_source: str | None = strawberry.field(default=None, description="MongoDB only. Defaults to `admin`.")


@strawberry.type(description="A connected external database. Credentials are never exposed.")
class DatabaseConnection:
    id: strawberry.ID
    name: str
    type: ConnectionTypeEnum
    host: str
    port: int
    database: str
    username: str
    ssl_mode: SslModeEnum
    status: ConnectionStatusEnum
    read_only_verified: bool
    last_tested_at: datetime | None
    last_error: str | None
    schema_discovered_at: datetime | None
    revoked_at: datetime | None
    created_at: datetime
    _uuid: strawberry.Private[object]

    @strawberry.field(description="Number of tables/collections in the discovered schema.")
    async def table_count(self, info: Info) -> int | None:
        snap = await info.context.loaders.snapshots.load(self._uuid)
        return len(snap.metadata_json["tables"]) if snap else None

    @classmethod
    def from_model(cls, c: DbConnection) -> "DatabaseConnection":
        return cls(
            id=strawberry.ID(str(c.id)),
            name=c.name,
            type=ConnectionType(c.type),
            host=c.host,
            port=c.port,
            database=c.database,
            username=c.username,
            ssl_mode=SslMode(c.ssl_mode),
            status=ConnectionStatus(c.status),
            read_only_verified=c.read_only_verified,
            last_tested_at=c.last_tested_at,
            last_error=c.last_error,
            schema_discovered_at=c.schema_discovered_at,
            revoked_at=c.revoked_at,
            created_at=c.created_at,
            _uuid=c.id,
        )


@strawberry.type
class DatabaseConnectionPage:
    items: list[DatabaseConnection]
    page_info: PageInfo
    total_count: int


@strawberry.type
class ConnectionTestResult:
    success: bool
    message: str
    latency_ms: float | None
    read_only_verified: bool
    warnings: list[str]

    @classmethod
    def from_outcome(cls, o: ConnectionTestOutcome) -> "ConnectionTestResult":
        return cls(success=o.success, message=o.message, latency_ms=o.latency_ms, read_only_verified=o.read_only_verified, warnings=o.warnings)


@strawberry.type
class TableColumn:
    name: str
    type: str
    nullable: bool
    primary_key: bool
    default: str | None
    comment: str | None

    @classmethod
    def from_info(cls, c: ColumnInfo) -> "TableColumn":
        return cls(name=c.name, type=c.type, nullable=c.nullable, primary_key=c.primary_key, default=c.default, comment=c.comment)


@strawberry.type
class ForeignKey:
    columns: list[str]
    referenced_schema: str | None
    referenced_table: str
    referenced_columns: list[str]

    @classmethod
    def from_info(cls, f: ForeignKeyInfo) -> "ForeignKey":
        return cls(columns=f.columns, referenced_schema=f.ref_schema, referenced_table=f.ref_table, referenced_columns=f.ref_columns)


@strawberry.type(description="A link between tables. `inferred` links are guessed from naming and are hints only.")
class TableRelationship:
    from_schema: str | None
    from_table: str
    from_columns: list[str]
    to_schema: str | None
    to_table: str
    to_columns: list[str]
    inferred: bool

    @classmethod
    def from_info(cls, r: Relationship) -> "TableRelationship":
        return cls(
            from_schema=r.from_schema, from_table=r.from_table, from_columns=r.from_columns,
            to_schema=r.to_schema, to_table=r.to_table, to_columns=r.to_columns, inferred=r.inferred,
        )


@strawberry.type
class TableSummary:
    schema: str | None
    name: str
    kind: str
    column_count: int
    row_estimate: int | None
    comment: str | None
    ai_description: str | None

    @classmethod
    def from_info(cls, t: TableInfo, ai_description: str | None = None) -> "TableSummary":
        return cls(
            schema=t.schema, name=t.name, kind=t.kind, column_count=len(t.columns), row_estimate=t.row_estimate,
            comment=t.comment, ai_description=ai_description,
        )


@strawberry.type
class TableDetails:
    schema: str | None
    name: str
    kind: str
    comment: str | None
    row_estimate: int | None
    primary_key: list[str]
    columns: list[TableColumn]
    foreign_keys: list[ForeignKey]
    relationships: list[TableRelationship] = strawberry.field(description="Links to and from this table.")
    ai_description: str | None

    @classmethod
    def from_info(cls, t: TableInfo, rels: list[Relationship], ai_description: str | None = None) -> "TableDetails":
        return cls(
            schema=t.schema, name=t.name, kind=t.kind, comment=t.comment, row_estimate=t.row_estimate,
            primary_key=t.primary_key,
            columns=[TableColumn.from_info(c) for c in t.columns],
            foreign_keys=[ForeignKey.from_info(f) for f in t.foreign_keys],
            relationships=[TableRelationship.from_info(r) for r in rels],
            ai_description=ai_description,
        )


@strawberry.type
class TablePage:
    items: list[TableSummary]
    page_info: PageInfo
    total_count: int


@strawberry.type(name="DatabaseSchema", description="Discovered metadata. Row data is never stored.")
class DatabaseSchemaType:
    connection_id: strawberry.ID
    version: int
    discovered_at: datetime
    table_count: int
    truncated: bool = strawberry.field(description="True if the table limit cut discovery short.")
    ai_description: str | None = strawberry.field(description="Overview written by the AI model; null until description_status is READY.")
    description_status: str = strawberry.field(description="NONE | PENDING | READY | FAILED | DISABLED")
    description_model: str | None
    described_at: datetime | None
    skipped_tables: list[str] = strawberry.field(description="Objects the account lacked permission to read.")
    relationships: list[TableRelationship]

    @classmethod
    def build(cls, snap: SchemaSnapshot, meta) -> "DatabaseSchemaType":
        return cls(
            connection_id=strawberry.ID(str(snap.connection_id)),
            version=snap.version,
            discovered_at=snap.created_at,
            table_count=len(meta.tables),
            truncated=meta.truncated,
            ai_description=snap.ai_description,
            description_status=snap.description_status,
            description_model=snap.description_model,
            described_at=snap.described_at,
            skipped_tables=meta.skipped,
            relationships=[TableRelationship.from_info(r) for r in meta.relationships[:500]],
        )
