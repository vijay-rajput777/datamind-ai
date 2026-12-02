import time
from datetime import date, datetime
from decimal import Decimal

from bson import Binary, Decimal128, Int64, ObjectId, Timestamp
from pymongo import AsyncMongoClient

from app.connectors.errors import to_connector_error, to_query_failed
from app.connectors.serialize import jsonable
from app.connectors.base import DatabaseConnector
from app.connectors.relationships import infer_relationships
from app.connectors.ssrf import resolve_target
from app.connectors.tls import connect_host
from app.connectors.types import (
    QueryResult,
    ColumnInfo,
    ConnectionParams,
    PermissionReport,
    SchemaMetadata,
    SslMode,
    TableInfo,
)
from app.core.config import Settings

WRITE_ACTIONS = frozenset(
    {
        "insert", "update", "remove", "createCollection", "dropCollection", "dropDatabase", "createIndex",
        "dropIndex", "renameCollectionSameDB", "collMod", "anyAction", "createUser", "dropUser", "createRole",
        "dropRole", "grantRole", "revokeRole", "bypassDocumentValidation",
    }
)
MAX_FIELD_DEPTH = 3
MAX_FIELDS_PER_COLLECTION = 200


def tls_options(mode: SslMode) -> dict:
    if mode == SslMode.DISABLE:
        return {"tls": False}
    if mode == SslMode.REQUIRE:
        return {"tls": True, "tlsAllowInvalidCertificates": True, "tlsAllowInvalidHostnames": True}
    return {"tls": True}


def analyze_mongo_privileges(privileges: list[dict]) -> PermissionReport:
    actions: set[str] = set()
    for priv in privileges:
        actions.update(a for a in priv.get("actions", []) if a in WRITE_ACTIONS)
    if not privileges:
        return PermissionReport(False, ["No privileges were reported; the account could not be verified as read-only."])
    warnings = [f"The account holds write/administrative actions: {', '.join(sorted(actions))}."] if actions else []
    return PermissionReport(read_only=not actions, warnings=warnings)


def bson_type(value) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, Int64)):
        return "int"
    if isinstance(value, float):
        return "double"
    if isinstance(value, (Decimal128, Decimal)):
        return "decimal"
    if isinstance(value, str):
        return "string"
    if isinstance(value, ObjectId):
        return "objectId"
    if isinstance(value, (datetime, date)):
        return "date"
    if isinstance(value, (bytes, Binary)):
        return "binData"
    if isinstance(value, Timestamp):
        return "timestamp"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, (list, tuple)):
        inner = sorted({bson_type(v) for v in value})
        return f"array<{'|'.join(inner)}>" if inner else "array"
    return type(value).__name__


def infer_fields(docs: list[dict]) -> list[ColumnInfo]:
    """Infer a flat field list (dotted paths for nested objects) from sampled documents."""
    types: dict[str, set[str]] = {}
    seen: dict[str, int] = {}

    def walk(doc: dict, prefix: str, depth: int) -> None:
        for key, value in doc.items():
            path = f"{prefix}{key}"
            if len(types) >= MAX_FIELDS_PER_COLLECTION and path not in types:
                continue
            types.setdefault(path, set()).add(bson_type(value))
            seen[path] = seen.get(path, 0) + 1
            if isinstance(value, dict) and depth < MAX_FIELD_DEPTH:
                walk(value, path + ".", depth + 1)

    for d in docs:
        walk(d, "", 1)
    total = len(docs)
    return [
        ColumnInfo(
            name=path,
            type=" | ".join(sorted(ts)),
            nullable=("null" in ts) or seen[path] < total,
            primary_key=path == "_id",
        )
        for path, ts in types.items()
    ]


class MongoConnector(DatabaseConnector):
    def __init__(self, params: ConnectionParams, settings: Settings) -> None:
        super().__init__(params, settings)
        self._client: AsyncMongoClient | None = None

    async def _get_client(self) -> AsyncMongoClient:
        if self._client is None:
            p, s = self.params, self.settings
            target = await resolve_target(p.host, p.port, s)
            ms = s.connect_timeout_seconds * 1000
            self._client = AsyncMongoClient(
                host=connect_host(p.ssl_mode, target.host, target.ip),
                port=target.port,
                username=p.username,
                password=p.password,
                authSource=p.auth_source or "admin",
                directConnection=True,  # never follow replica-set member lists to other hosts (SSRF)
                **tls_options(p.ssl_mode),
                serverSelectionTimeoutMS=ms,
                connectTimeoutMS=ms,
                socketTimeoutMS=s.query_timeout_seconds * 1000,
                maxPoolSize=s.remote_pool_size,
                retryWrites=False,
                appname="datamind",
            )
        return self._client

    async def ping(self) -> float:
        started = time.perf_counter()
        try:
            client = await self._get_client()
            await client[self.params.database].command("ping")
        except Exception as exc:
            raise to_connector_error(exc) from None
        return (time.perf_counter() - started) * 1000

    async def check_permissions(self) -> PermissionReport:
        try:
            client = await self._get_client()
            status = await client[self.params.database].command({"connectionStatus": 1, "showPrivileges": True})
        except Exception as exc:
            raise to_connector_error(exc) from None
        return analyze_mongo_privileges(status.get("authInfo", {}).get("authenticatedUserPrivileges", []))

    async def discover_schema(self) -> SchemaMetadata:
        s = self.settings
        try:
            db = (await self._get_client())[self.params.database]
            tables: list[TableInfo] = []
            truncated = False
            infos = sorted([c async for c in await db.list_collections()], key=lambda c: c["name"])
            for info in infos:
                name = info["name"]
                if name.startswith("system."):
                    continue
                if len(tables) >= s.schema_max_tables:
                    truncated = True
                    break
                coll = db[name]
                is_view = info.get("type") == "view"
                cursor = await coll.aggregate(
                    [{"$sample": {"size": s.mongo_sample_size}}], maxTimeMS=s.query_timeout_seconds * 1000
                )
                docs = [d async for d in cursor]
                estimate = None
                if not is_view:
                    estimate = await coll.estimated_document_count(maxTimeMS=s.query_timeout_seconds * 1000)
                tables.append(
                    TableInfo(
                        schema=None,
                        name=name,
                        kind="VIEW" if is_view else "COLLECTION",
                        columns=infer_fields(docs),
                        primary_key=["_id"] if not is_view else [],
                        row_estimate=estimate,
                    )
                )
        except Exception as exc:
            raise to_connector_error(exc) from None
        return SchemaMetadata(tables, infer_relationships(tables, []), truncated)

    async def execute_mongo(self, query, max_rows: int) -> QueryResult:
        started = time.perf_counter()
        ms = self.settings.query_timeout_seconds * 1000
        try:
            coll = (await self._get_client())[self.params.database][query.collection]
            if query.operation == "count":
                n = await coll.count_documents(query.filter, limit=query.limit, maxTimeMS=ms)
                return QueryResult(["count"], [[n]], False, (time.perf_counter() - started) * 1000)
            if query.operation == "aggregate":
                cursor = await coll.aggregate(query.pipeline, maxTimeMS=ms)
            else:
                cursor = coll.find(query.filter, query.projection, limit=query.limit, max_time_ms=ms)
                if query.sort:
                    cursor = cursor.sort(list(query.sort.items()))
            docs = [d async for d in cursor][:max_rows]
        except Exception as exc:
            raise to_query_failed(exc) from None
        columns: list[str] = []
        for d in docs:
            for k in d:
                if k not in columns:
                    columns.append(k)
        rows = [[jsonable(d.get(c)) for c in columns] for d in docs]
        return QueryResult(columns, rows, len(docs) >= query.limit, (time.perf_counter() - started) * 1000)

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
            self._client = None
