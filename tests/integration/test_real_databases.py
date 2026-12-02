"""Runs the real connectors against real servers.

    docker compose -f docker-compose.test.yml up -d --wait
    $env:DATAMIND_REAL_DB_TESTS = "1"; pytest tests/integration/test_real_databases.py
"""

import os

import pytest
from sqlalchemy import text

from app.connectors.errors import ConnectorError, FailureKind
from app.connectors.mongodb.connector import MongoConnector
from app.connectors.mysql.connector import MySQLConnector
from app.connectors.postgres.connector import PostgresConnector
from app.connectors.types import ConnectionParams, ConnectionType, SslMode
from tests.conftest import make_settings

pytestmark = pytest.mark.skipif(not os.getenv("DATAMIND_REAL_DB_TESTS"), reason="set DATAMIND_REAL_DB_TESTS=1 with docker-compose.test.yml up")

SETTINGS = make_settings(allowed_db_ports=[55432, 53306, 57017, 1], connect_timeout_seconds=5, query_timeout_seconds=5)
ENGINES = {
    "pg": (PostgresConnector, ConnectionType.POSTGRESQL, 55432, None),
    "mysql": (MySQLConnector, ConnectionType.MYSQL, 53306, None),
    "mongo": (MongoConnector, ConnectionType.MONGODB, 57017, "shop"),
}
ADMIN = {"pg": ("postgres", "postgres_pw", None), "mysql": ("root", "root_pw", None), "mongo": ("root", "root_pw", "admin")}


def make(kind, user="reader", password="reader_pw", database="shop", port=None, auth_source="__default__"):
    cls, ctype, default_port, default_auth = ENGINES[kind]
    auth = default_auth if auth_source == "__default__" else auth_source
    params = ConnectionParams(ctype, "127.0.0.1", port or default_port, database, user, password, SslMode.DISABLE, auth)
    return cls(params, SETTINGS)


@pytest.fixture(params=["pg", "mysql", "mongo"])
async def kind(request):
    return request.param


async def test_ping_and_read_only_account(kind):
    c = make(kind)
    try:
        assert await c.ping() > 0
        report = await c.check_permissions()
        assert report.read_only, report.warnings
    finally:
        await c.close()


async def test_writer_and_admin_accounts_are_not_read_only(kind):
    for user, pw, auth in (("writer", "writer_pw", "__default__"), (*ADMIN[kind][:2], ADMIN[kind][2] if kind == "mongo" else "__default__")):
        c = make(kind, user, pw, auth_source=auth)
        try:
            report = await c.check_permissions()
            assert not report.read_only and report.warnings, user
        finally:
            await c.close()


async def test_discovery(kind):
    c = make(kind)
    try:
        meta = await c.discover_schema()
    finally:
        await c.close()
    tables = {t.name: t for t in meta.tables}
    assert {"customers", "orders"} <= set(tables)
    assert all(t.schema in (None, "public") for t in meta.tables)
    rels = {(r.from_table, tuple(r.from_columns), r.to_table, r.inferred) for r in meta.relationships}

    if kind == "mongo":
        assert tables["customers"].kind == "COLLECTION" and tables["customers"].primary_key == ["_id"]
        cols = {col.name: col for col in tables["customers"].columns}
        assert cols["address.city"].nullable and cols["name"].type == "string"
        assert tables["customers"].row_estimate == 2
        assert ("orders", ("customer_id",), "customers", True) in rels
        return

    assert tables["order_totals"].kind == "VIEW"
    orders = tables["orders"]
    assert orders.primary_key == ["id"] and [f.ref_table for f in orders.foreign_keys] == ["customers"]
    assert ("orders", ("customer_id",), "customers", False) in rels  # declared FK
    assert ("order_items", ("order_id",), "orders", True) in rels  # inferred
    assert tables["customers"].comment == "People who buy things"
    ctype = {c_.name: c_.type for c_ in orders.columns}["total"]
    assert "NUMERIC" in ctype.upper() or "DECIMAL" in ctype.upper()


async def test_discovery_does_not_leak_row_data(kind):
    c = make(kind)
    try:
        blob = str((await c.discover_schema()).to_dict())
    finally:
        await c.close()
    assert "ada@example.com" not in blob and "Linus" not in blob


@pytest.mark.parametrize("kind", ["pg", "mysql"])
async def test_session_is_read_only_even_for_a_writer_account(kind):
    """Defence in depth: the connector forces read-only sessions regardless of account privileges."""
    c = make(kind, "writer", "writer_pw")
    try:
        async with c.engine.connect() as conn:
            assert (await conn.execute(text("SELECT count(*) FROM customers"))).scalar() == 2
            with pytest.raises(Exception) as ei:
                await conn.execute(text("INSERT INTO customers(name) VALUES ('mallory')"))
            assert "read-only" in str(ei.value).lower() or "read only" in str(ei.value).lower()
    finally:
        await c.close()


async def test_pg_statement_timeout_enforced():
    c = make("pg")
    try:
        async with c.engine.connect() as conn:
            with pytest.raises(Exception) as ei:
                await conn.execute(text("SELECT pg_sleep(30)"))
        assert "timeout" in str(ei.value).lower()
    finally:
        await c.close()


async def test_wrong_password(kind):
    c = make(kind, password="definitely-wrong")
    try:
        with pytest.raises(ConnectorError) as ei:
            await c.ping()
        assert ei.value.kind == FailureKind.AUTH
        assert "definitely-wrong" not in ei.value.public_message
    finally:
        await c.close()


@pytest.mark.parametrize("kind", ["pg", "mysql"])
async def test_missing_database(kind):
    c = make(kind, database="no_such_db")
    try:
        with pytest.raises(ConnectorError) as ei:
            await c.ping()
        assert ei.value.kind in (FailureKind.DATABASE_NOT_FOUND, FailureKind.AUTH)  # MySQL may report access denied
    finally:
        await c.close()


async def test_unreachable_port(kind):
    c = make(kind, port=1)
    try:
        with pytest.raises(ConnectorError) as ei:
            await c.ping()
        assert ei.value.kind in (FailureKind.UNREACHABLE, FailureKind.TIMEOUT)
    finally:
        await c.close()


async def test_real_connectors_refuse_private_targets_by_default(kind):
    """SSRF guard applies on the real connect path: loopback is refused when private hosts are disallowed."""
    cls, ctype, port, auth = ENGINES[kind]
    strict = make_settings(allow_private_db_hosts=False, allowed_db_ports=[port])
    c = cls(ConnectionParams(ctype, "127.0.0.1", port, "shop", "reader", "reader_pw", SslMode.DISABLE, auth), strict)
    try:
        with pytest.raises(ConnectorError) as ei:
            await c.ping()
        assert ei.value.kind == FailureKind.BLOCKED
    finally:
        await c.close()


# --- end to end through GraphQL (real connectors, no overrides) ------------------

E2E_CASES = {
    "pg": ("POSTGRESQL", 55432, None),
    "mysql": ("MYSQL", 53306, None),
    "mongo": ("MONGODB", 57017, "shop"),
}


async def test_graphql_end_to_end(kind):
    import fakeredis.aioredis
    from httpx import ASGITransport, AsyncClient

    from app.main import create_app
    from app.models import Base
    from tests.conftest import GraphQL, register_user
    from tests.integration.test_connections_graphql import CREATE, DELETE, LIST, SCHEMA, TABLES, TEST, code

    ctype, port, auth = E2E_CASES[kind]
    app = create_app(SETTINGS, redis=fakeredis.aioredis.FakeRedis(decode_responses=True))
    async with app.router.lifespan_context(app):
        async with app.state.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            gql = GraphQL(c)
            token = await register_user(gql, f"{kind}@example.com")

            def variables(user, pw, name, **extra):
                i = dict(name=name, type=ctype, host="127.0.0.1", port=port, database="shop", username=user, password=pw, sslMode="DISABLE")
                if auth:
                    i["authSource"] = auth
                return {"i": {**i, **extra}}

            # a writable account is refused and nothing is stored
            refused = await gql(CREATE, variables("writer", "writer_pw", "w"), token=token)
            assert code(refused) == "NOT_READ_ONLY", refused
            assert (await gql(LIST, {"f": 5}, token=token))["data"]["databaseConnections"]["totalCount"] == 0

            # wrong password: coarse error, password never echoed
            wrong = await gql(CREATE, variables("reader", "nope-nope", "x"), token=token)
            assert wrong["errors"][0]["extensions"]["reason"] == "AUTH" and "nope-nope" not in str(wrong)

            created = await gql(CREATE, variables("reader", "reader_pw", "Shop"), token=token)
            assert "errors" not in created, created
            conn_data = created["data"]["createDatabaseConnection"]
            assert conn_data["readOnlyVerified"] is True and conn_data["tableCount"] >= 2
            assert "reader_pw" not in str(created)
            cid = conn_data["id"]

            tested = (await gql(TEST, {"id": cid}, token=token))["data"]["testDatabaseConnection"]
            assert tested["success"] and tested["readOnlyVerified"]

            schema = (await gql(SCHEMA, {"id": cid}, token=token))["data"]["databaseSchema"]
            assert any(r["fromTable"] == "orders" and r["toTable"] == "customers" for r in schema["relationships"])
            tables = (await gql(TABLES, {"id": cid, "f": 50}, token=token))["data"]["databaseTables"]
            assert {"customers", "orders"} <= {t["name"] for t in tables["items"]}

            assert (await gql(DELETE, {"id": cid}, token=token))["data"]["deleteDatabaseConnection"] is True
            assert len(app.state.connector_manager) == 0
