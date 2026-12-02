import fakeredis.aioredis
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from app.connectors.errors import FailureKind
from app.connectors.types import ConnectionType, PermissionReport
from app.main import create_app
from app.models import AuditLog, Base, DbConnection, SchemaSnapshot
from tests.conftest import GraphQL, make_settings, register_user
from tests.helpers import make_shop_db, sqlite_factory

PASSWORD = "S3cr3t-Passw0rd-XYZ"

CREATE = """mutation($i: CreateDatabaseConnectionInput!){
  createDatabaseConnection(input:$i){ id name type host port database username sslMode status readOnlyVerified tableCount schemaDiscoveredAt } }"""
LIST = "query($f:Int,$a:String){ databaseConnections(first:$f, after:$a){ totalCount pageInfo{hasNextPage endCursor} items{ id name tableCount } } }"
TEST = "mutation($id:ID!){ testDatabaseConnection(id:$id){ success message latencyMs readOnlyVerified warnings } }"
DELETE = "mutation($id:ID!){ deleteDatabaseConnection(id:$id) }"
REVOKE = "mutation($id:ID!){ revokeDatabaseConnection(id:$id){ id status revokedAt } }"
REFRESH = "mutation($id:ID!){ refreshDatabaseSchema(id:$id){ id schemaDiscoveredAt } }"
SCHEMA = "query($id:ID!){ databaseSchema(connectionId:$id){ connectionId version tableCount truncated skippedTables aiDescription relationships{ fromTable fromColumns toTable toColumns inferred } } }"
TABLES = "query($id:ID!,$f:Int,$a:String){ databaseTables(connectionId:$id, first:$f, after:$a){ totalCount pageInfo{hasNextPage endCursor} items{ name kind columnCount } } }"
DETAILS = """query($id:ID!,$t:String!){ databaseTableDetails(connectionId:$id, table:$t){
  name kind primaryKey columns{ name type nullable primaryKey } foreignKeys{ columns referencedTable referencedColumns }
  relationships{ fromTable toTable inferred } } }"""


def inp(**kw):
    base = dict(name="Shop", type="POSTGRESQL", host="db.example.com", port=5432, database="shop", username="reader", password=PASSWORD, sslMode="DISABLE")
    return {"i": {**base, **kw}}


def code(resp):
    return resp["errors"][0]["extensions"]["code"]


@pytest.fixture
def shop(tmp_path):
    return make_shop_db(tmp_path / "shop.db")


@pytest_asyncio.fixture
async def app(shop):
    application = create_app(make_settings(connection_ops_per_10_min=50), redis=fakeredis.aioredis.FakeRedis(decode_responses=True))
    async with application.router.lifespan_context(application):
        async with application.state.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        application.state.connector_registry.register(ConnectionType.POSTGRESQL, sqlite_factory(shop))
        yield application


@pytest_asyncio.fixture
async def gql_client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield GraphQL(c)


@pytest_asyncio.fixture
async def alice(gql_client):
    return await register_user(gql_client, "alice@example.com")


@pytest_asyncio.fixture
async def bob(gql_client):
    return await register_user(gql_client, "bob@example.com")


async def make_conn(gql, token, **kw) -> str:
    resp = await gql(CREATE, inp(**kw), token=token)
    assert "errors" not in resp, resp
    return resp["data"]["createDatabaseConnection"]["id"]


async def test_requires_authentication(gql_client):
    assert code(await gql_client(CREATE, inp())) == "UNAUTHENTICATED"
    assert code(await gql_client(LIST, {"f": 5})) == "UNAUTHENTICATED"


async def test_create_connection_returns_metadata_and_never_credentials(gql_client, alice, app):
    resp = await gql_client(CREATE, inp(), token=alice)
    data = resp["data"]["createDatabaseConnection"]
    assert data["status"] == "ACTIVE" and data["readOnlyVerified"] is True and data["tableCount"] == 4
    assert data["type"] == "POSTGRESQL" and data["sslMode"] == "DISABLE" and data["schemaDiscoveredAt"]
    assert PASSWORD not in str(resp)

    # No GraphQL type exposes a password/secret field.
    for t in ("DatabaseConnection", "ConnectionTestResult", "DatabaseSchema"):
        intro = await gql_client('query($n:String!){ __type(name:$n){ fields{ name } } }', {"n": t})
        names = {f["name"].lower() for f in intro["data"]["__type"]["fields"]}
        assert not {"password", "secret", "encryptedsecret", "connectionstring"} & names

    # At rest: ciphertext only, decryptable with the vault, bound to the record.
    async with app.state.db.session() as s:
        row = (await s.scalars(select(DbConnection))).one()
        assert PASSWORD.encode() not in row.encrypted_secret
        assert app.state.vault.decrypt(row.id, row.encrypted_secret) == {"password": PASSWORD}
        snap = (await s.scalars(select(SchemaSnapshot))).one()
        assert PASSWORD not in str(snap.metadata_json)
        audit = (await s.scalars(select(AuditLog).where(AuditLog.action == "connection.create"))).one()
        assert PASSWORD not in f"{audit.resource}{audit.action}{audit.ip}"


async def test_queries_schema_tables_and_details(gql_client, alice):
    cid = await make_conn(gql_client, alice)

    resp = await gql_client(SCHEMA, {"id": cid}, token=alice)
    assert "errors" not in resp, resp
    schema = resp["data"]["databaseSchema"]
    assert schema["tableCount"] == 4 and schema["version"] == 1 and not schema["truncated"] and schema["skippedTables"] == []
    assert schema["aiDescription"] is None  # generated in Phase 4
    rels = {(r["fromTable"], r["toTable"], r["inferred"]) for r in schema["relationships"]}
    assert ("orders", "customers", False) in rels and ("order_items", "orders", True) in rels

    p1 = (await gql_client(TABLES, {"id": cid, "f": 2}, token=alice))["data"]["databaseTables"]
    assert p1["totalCount"] == 4 and len(p1["items"]) == 2 and p1["pageInfo"]["hasNextPage"]
    p2 = (await gql_client(TABLES, {"id": cid, "f": 10, "a": p1["pageInfo"]["endCursor"]}, token=alice))["data"]["databaseTables"]
    assert len(p2["items"]) == 2 and not p2["pageInfo"]["hasNextPage"]
    assert {t["name"] for t in p1["items"] + p2["items"]} == {"customers", "orders", "order_items", "order_totals"}
    assert {t["name"]: t["kind"] for t in p1["items"] + p2["items"]}["order_totals"] == "VIEW"

    d = (await gql_client(DETAILS, {"id": cid, "t": "orders"}, token=alice))["data"]["databaseTableDetails"]
    assert d["primaryKey"] == ["id"] and d["foreignKeys"] == [{"columns": ["customer_id"], "referencedTable": "customers", "referencedColumns": ["id"]}]
    cols = {c["name"]: c for c in d["columns"]}
    assert cols["id"]["primaryKey"] and cols["customer_id"]["nullable"] is False
    assert {(r["fromTable"], r["toTable"]) for r in d["relationships"]} == {("orders", "customers"), ("order_items", "orders")}

    assert code(await gql_client(DETAILS, {"id": cid, "t": "nope"}, token=alice)) == "NOT_FOUND"
    assert code(await gql_client(SCHEMA, {"id": "not-a-uuid"}, token=alice)) == "VALIDATION_FAILED"


async def test_users_cannot_see_or_touch_each_others_connections(gql_client, alice, bob):
    cid = await make_conn(gql_client, alice)
    assert (await gql_client(LIST, {"f": 10}, token=bob))["data"]["databaseConnections"]["totalCount"] == 0
    for query, vars_ in (
        (SCHEMA, {"id": cid}), (TABLES, {"id": cid, "f": 5}), (DETAILS, {"id": cid, "t": "orders"}),
        (TEST, {"id": cid}), (DELETE, {"id": cid}), (REVOKE, {"id": cid}), (REFRESH, {"id": cid}),
    ):
        assert code(await gql_client(query, vars_, token=bob)) == "NOT_FOUND", query[:40]
    # still intact for the owner
    assert (await gql_client(LIST, {"f": 10}, token=alice))["data"]["databaseConnections"]["totalCount"] == 1
    # same name is fine for a different user
    await make_conn(gql_client, bob)


async def test_list_pagination_and_loader(gql_client, alice):
    for i in range(3):
        await make_conn(gql_client, alice, name=f"db{i}")
    p1 = (await gql_client(LIST, {"f": 2}, token=alice))["data"]["databaseConnections"]
    assert len(p1["items"]) == 2 and p1["totalCount"] == 3 and p1["pageInfo"]["hasNextPage"]
    assert all(i["tableCount"] == 4 for i in p1["items"])
    p2 = (await gql_client(LIST, {"f": 2, "a": p1["pageInfo"]["endCursor"]}, token=alice))["data"]["databaseConnections"]
    assert len(p2["items"]) == 1


async def test_validation_and_conflicts(gql_client, alice):
    assert code(await gql_client(CREATE, inp(port=0), token=alice)) == "VALIDATION_FAILED"
    assert code(await gql_client(CREATE, inp(name="  "), token=alice)) == "VALIDATION_FAILED"
    assert code(await gql_client(CREATE, inp(host="bad\nhost"), token=alice)) == "VALIDATION_FAILED"
    assert code(await gql_client(CREATE, inp(password=""), token=alice)) == "VALIDATION_FAILED"
    await make_conn(gql_client, alice)
    assert code(await gql_client(CREATE, inp(), token=alice)) == "NAME_TAKEN"


async def test_connection_limit(app, gql_client, alice):
    app.state.settings.max_connections_per_user  # default 20; lower it for the test
    object.__setattr__(app.state.settings, "max_connections_per_user", 2)
    await make_conn(gql_client, alice, name="a")
    await make_conn(gql_client, alice, name="b")
    assert code(await gql_client(CREATE, inp(name="c"), token=alice)) == "CONNECTION_LIMIT"


async def test_non_read_only_account_is_rejected_and_nothing_persists(app, shop, gql_client, alice):
    bad = PermissionReport(False, ["The account can modify data in at least one table."])
    app.state.connector_registry.register(ConnectionType.POSTGRESQL, sqlite_factory(shop, report=bad))
    resp = await gql_client(CREATE, inp(), token=alice)
    assert code(resp) == "NOT_READ_ONLY"
    assert resp["errors"][0]["extensions"]["warnings"] == bad.warnings
    assert (await gql_client(LIST, {"f": 5}, token=alice))["data"]["databaseConnections"]["totalCount"] == 0


async def test_policy_can_allow_non_read_only_but_flags_it(app, shop, gql_client, alice):
    object.__setattr__(app.state.settings, "require_read_only_accounts", False)
    app.state.connector_registry.register(ConnectionType.POSTGRESQL, sqlite_factory(shop, report=PermissionReport(False, ["w"])))
    resp = await gql_client(CREATE, inp(), token=alice)
    assert resp["data"]["createDatabaseConnection"]["readOnlyVerified"] is False


@pytest.mark.parametrize("kind,reason,retryable", [
    (FailureKind.AUTH, "AUTH", False), (FailureKind.UNREACHABLE, "UNREACHABLE", True), (FailureKind.TIMEOUT, "TIMEOUT", True),
])
async def test_failed_connection_gives_coarse_error_and_saves_nothing(app, shop, gql_client, alice, kind, reason, retryable):
    app.state.connector_registry.register(ConnectionType.POSTGRESQL, sqlite_factory(shop, fail_with=kind))
    resp = await gql_client(CREATE, inp(host="internal-db.corp", password=PASSWORD), token=alice)
    err = resp["errors"][0]
    assert err["extensions"]["code"] == "CONNECTION_FAILED" and err["extensions"]["reason"] == reason
    assert err["extensions"]["retryable"] is retryable
    assert "internal-db.corp" not in str(resp) and PASSWORD not in str(resp)
    assert (await gql_client(LIST, {"f": 5}, token=alice))["data"]["databaseConnections"]["totalCount"] == 0


async def test_ssrf_guard_blocks_private_targets_on_the_real_connect_path(gql_client, alice):
    """Real PostgresConnector (registry not overridden) with private hosts disallowed."""
    settings = make_settings(allow_private_db_hosts=False)
    app = create_app(settings, redis=fakeredis.aioredis.FakeRedis(decode_responses=True))
    async with app.router.lifespan_context(app):
        async with app.state.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            gql = GraphQL(c)
            token = await register_user(gql, "carol@example.com")
            for host in ("127.0.0.1", "169.254.169.254", "10.0.0.5", "localhost", "[::1]"):
                resp = await gql(CREATE, inp(host=host), token=token)
                assert resp["errors"][0]["extensions"]["reason"] == "BLOCKED", host
            resp = await gql(CREATE, inp(host="example.com", port=22), token=token)  # disallowed port
            assert resp["errors"][0]["extensions"]["reason"] == "BLOCKED"


async def test_test_mutation_updates_status(app, shop, gql_client, alice):
    cid = await make_conn(gql_client, alice)
    ok = (await gql_client(TEST, {"id": cid}, token=alice))["data"]["testDatabaseConnection"]
    assert ok["success"] and ok["readOnlyVerified"] and ok["latencyMs"] is not None

    # the database becomes unreachable: the result is a structured failure and status flips
    app.state.connector_registry.register(ConnectionType.POSTGRESQL, sqlite_factory(shop, fail_with=FailureKind.UNREACHABLE))
    await app.state.connector_manager.evict(__import__("uuid").UUID(cid))
    bad = (await gql_client(TEST, {"id": cid}, token=alice))["data"]["testDatabaseConnection"]
    assert bad["success"] is False and "reach" in bad["message"].lower()
    async with app.state.db.session() as s:
        row = (await s.scalars(select(DbConnection))).one()
        assert row.status == "FAILED" and row.last_error


async def test_refresh_schema_picks_up_changes(shop, gql_client, alice):
    import sqlite3

    cid = await make_conn(gql_client, alice)
    con = sqlite3.connect(shop)
    con.execute("CREATE TABLE refunds (id INTEGER PRIMARY KEY, order_id INTEGER)")
    con.commit()
    con.close()
    assert "errors" not in await gql_client(REFRESH, {"id": cid}, token=alice)
    schema = (await gql_client(SCHEMA, {"id": cid}, token=alice))["data"]["databaseSchema"]
    assert schema["tableCount"] == 5 and schema["version"] == 2


async def test_revoke_destroys_credentials_but_keeps_metadata(app, gql_client, alice):
    cid = await make_conn(gql_client, alice)
    assert len(app.state.connector_manager) == 1
    rev = (await gql_client(REVOKE, {"id": cid}, token=alice))["data"]["revokeDatabaseConnection"]
    assert rev["status"] == "REVOKED" and rev["revokedAt"]
    assert len(app.state.connector_manager) == 0  # pool closed
    async with app.state.db.session() as s:
        assert (await s.scalars(select(DbConnection))).one().encrypted_secret is None
    assert code(await gql_client(TEST, {"id": cid}, token=alice)) == "CONNECTION_REVOKED"
    assert code(await gql_client(REFRESH, {"id": cid}, token=alice)) == "CONNECTION_REVOKED"
    assert (await gql_client(SCHEMA, {"id": cid}, token=alice))["data"]["databaseSchema"]["tableCount"] == 4


async def test_delete_removes_everything(app, gql_client, alice):
    cid = await make_conn(gql_client, alice)
    assert (await gql_client(DELETE, {"id": cid}, token=alice))["data"]["deleteDatabaseConnection"] is True
    assert len(app.state.connector_manager) == 0
    async with app.state.db.session() as s:
        assert (await s.scalars(select(DbConnection))).all() == []
        assert (await s.scalars(select(SchemaSnapshot))).all() == []
    assert code(await gql_client(SCHEMA, {"id": cid}, token=alice)) == "NOT_FOUND"
    await make_conn(gql_client, alice)  # name is reusable


async def test_connection_attempts_are_throttled(app, gql_client, alice):
    object.__setattr__(app.state.settings, "connection_ops_per_10_min", 3)
    cid = await make_conn(gql_client, alice)  # 1
    await gql_client(TEST, {"id": cid}, token=alice)  # 2
    await gql_client(TEST, {"id": cid}, token=alice)  # 3
    assert code(await gql_client(TEST, {"id": cid}, token=alice)) == "RATE_LIMITED"
