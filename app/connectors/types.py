"""Connector-neutral value types: connection parameters and discovered metadata."""

from dataclasses import asdict, dataclass, field
from enum import StrEnum


class ConnectionType(StrEnum):
    POSTGRESQL = "POSTGRESQL"
    MYSQL = "MYSQL"
    MONGODB = "MONGODB"


class ConnectionStatus(StrEnum):
    ACTIVE = "ACTIVE"
    FAILED = "FAILED"
    REVOKED = "REVOKED"


class SslMode(StrEnum):
    DISABLE = "DISABLE"
    REQUIRE = "REQUIRE"  # encrypted, certificate not verified
    VERIFY_FULL = "VERIFY_FULL"  # encrypted, certificate and hostname verified


@dataclass(frozen=True)
class ConnectionParams:
    type: ConnectionType
    host: str
    port: int
    database: str
    username: str
    password: str = field(repr=False)  # never printed
    ssl_mode: SslMode = SslMode.REQUIRE
    auth_source: str | None = None  # MongoDB only; defaults to "admin"


@dataclass
class PermissionReport:
    read_only: bool
    warnings: list[str] = field(default_factory=list)


@dataclass
class ColumnInfo:
    name: str
    type: str
    nullable: bool = True
    primary_key: bool = False
    default: str | None = None
    comment: str | None = None


@dataclass
class ForeignKeyInfo:
    columns: list[str]
    ref_schema: str | None
    ref_table: str
    ref_columns: list[str]


@dataclass
class TableInfo:
    schema: str | None
    name: str
    kind: str = "TABLE"  # TABLE | VIEW | COLLECTION
    columns: list[ColumnInfo] = field(default_factory=list)
    primary_key: list[str] = field(default_factory=list)
    foreign_keys: list[ForeignKeyInfo] = field(default_factory=list)
    row_estimate: int | None = None
    comment: str | None = None


@dataclass
class Relationship:
    from_schema: str | None
    from_table: str
    from_columns: list[str]
    to_schema: str | None
    to_table: str
    to_columns: list[str]
    inferred: bool = False  # True: guessed from naming conventions, not a declared constraint


@dataclass
class SchemaMetadata:
    tables: list[TableInfo] = field(default_factory=list)
    relationships: list[Relationship] = field(default_factory=list)
    truncated: bool = False
    skipped: list[str] = field(default_factory=list)  # objects the account could not read

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "SchemaMetadata":
        tables = [
            TableInfo(
                **{
                    **t,
                    "columns": [ColumnInfo(**c) for c in t["columns"]],
                    "foreign_keys": [ForeignKeyInfo(**f) for f in t["foreign_keys"]],
                }
            )
            for t in d["tables"]
        ]
        return cls(
            tables=tables,
            relationships=[Relationship(**r) for r in d["relationships"]],
            truncated=d.get("truncated", False),
            skipped=d.get("skipped", []),
        )


@dataclass
class QueryResult:
    """Rows from a read-only query. Values are JSON-safe; `rows[i]` aligns with `columns`."""

    columns: list[str]
    rows: list[list]
    truncated: bool = False
    elapsed_ms: float = 0.0
