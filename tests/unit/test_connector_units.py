import asyncio
import ssl
import uuid
from datetime import datetime

import pytest
from bson import Decimal128, ObjectId
from cryptography.fernet import Fernet

from app.connectors.errors import ConnectorError, FailureKind, classify
from app.connectors.manager import ConnectorManager
from app.connectors.mongodb.connector import analyze_mongo_privileges, bson_type, infer_fields
from app.connectors.mysql.connector import parse_mysql_grants
from app.connectors.relationships import infer_relationships
from app.connectors.types import ColumnInfo, SchemaMetadata, TableInfo
from app.core.crypto import SecretVault, VaultError


# --- vault -------------------------------------------------------------------


def test_vault_roundtrip_and_not_plaintext():
    vault = SecretVault(Fernet.generate_key().decode())
    rid = uuid.uuid4()
    token = vault.encrypt(rid, {"password": "hunter2"})
    assert b"hunter2" not in token
    assert vault.decrypt(rid, token) == {"password": "hunter2"}


def test_vault_rejects_ciphertext_moved_to_another_record():
    vault = SecretVault(Fernet.generate_key().decode())
    token = vault.encrypt(uuid.uuid4(), {"password": "x"})
    with pytest.raises(VaultError):
        vault.decrypt(uuid.uuid4(), token)


def test_vault_rejects_tampering_and_wrong_key():
    k1, k2 = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    rid = uuid.uuid4()
    token = SecretVault(k1).encrypt(rid, {"password": "x"})
    with pytest.raises(VaultError):
        SecretVault(k2).decrypt(rid, token)
    with pytest.raises(VaultError):
        SecretVault(k1).decrypt(rid, token[:-3] + b"abc")


def test_vault_key_rotation():
    old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
    rid = uuid.uuid4()
    token = SecretVault(old).encrypt(rid, {"password": "x"})
    rotating = SecretVault(f"{new},{old}")  # newest first; old still decrypts
    assert rotating.decrypt(rid, token)["password"] == "x"
    rotated = rotating.rotate(token)
    assert SecretVault(new).decrypt(rid, rotated)["password"] == "x"  # no longer needs the old key


# --- relationships -----------------------------------------------------------


def table(name, cols, pk=("id",), schema=None):
    return TableInfo(schema, name, columns=[ColumnInfo(c, "int", primary_key=c in pk) for c in cols], primary_key=list(pk))


def test_relationship_inference_by_convention():
    tables = [
        table("customers", ["id", "name"]),
        table("orders", ["id", "customer_id"]),
        table("categories", ["id"]),
        table("products", ["id", "categoryId", "tenant_id"]),  # camelCase; tenant has no table
        table("people", ["id", "person_id"]),  # self-reference must be ignored
    ]
    rels = infer_relationships(tables, [])
    got = {(r.from_table, tuple(r.from_columns), r.to_table) for r in rels}
    assert ("orders", ("customer_id",), "customers") in got
    assert ("products", ("categoryId",), "categories") in got
    assert all(r.inferred for r in rels)
    assert not any(r.from_table == "products" and r.from_columns == ["tenant_id"] for r in rels)
    assert not any(r.from_table == "people" for r in rels)


def test_inference_skips_declared_and_composite_targets():
    from app.connectors.types import Relationship

    tables = [table("customers", ["id"]), table("orders", ["id", "customer_id"]), table("regions", ["a", "b"], pk=("a", "b")), table("shops", ["id", "region_id"])]
    declared = [Relationship(None, "orders", ["customer_id"], None, "customers", ["id"], False)]
    rels = infer_relationships(tables, declared)
    assert rels == []  # orders.customer_id already declared; regions has a composite PK


def test_schema_metadata_roundtrip():
    meta = SchemaMetadata([table("a", ["id", "b_id"]), table("b", ["id"])], truncated=True)
    meta.relationships = infer_relationships(meta.tables, [])
    assert SchemaMetadata.from_dict(meta.to_dict()) == meta


# --- permission analysis -----------------------------------------------------


def test_mysql_grants_read_only():
    r = parse_mysql_grants(["GRANT USAGE ON *.* TO `u`@`%`", "GRANT SELECT, SHOW VIEW ON `shop`.* TO `u`@`%`"])
    assert r.read_only and not r.warnings


@pytest.mark.parametrize(
    "grant",
    [
        "GRANT ALL PRIVILEGES ON *.* TO `u`@`%`",
        "GRANT SELECT, INSERT ON `shop`.* TO `u`@`%`",
        "GRANT SELECT, UPDATE (name) ON `shop`.`t` TO `u`@`%`",
        "GRANT SUPER ON *.* TO `u`@`%`",
        "grant delete on shop.* to u",
    ],
)
def test_mysql_grants_write_detected(grant):
    r = parse_mysql_grants(["GRANT USAGE ON *.* TO `u`@`%`", grant])
    assert not r.read_only and r.warnings


def test_mongo_privileges():
    assert analyze_mongo_privileges([{"actions": ["find", "listCollections", "collStats"]}]).read_only
    bad = analyze_mongo_privileges([{"actions": ["find", "insert", "dropCollection"]}])
    assert not bad.read_only and "insert" in bad.warnings[0]
    assert not analyze_mongo_privileges([]).read_only  # unverifiable is treated as not read-only


# --- mongo inference ---------------------------------------------------------


def test_bson_types():
    assert bson_type(ObjectId()) == "objectId"
    assert bson_type(True) == "bool" and bson_type(3) == "int" and bson_type(1.5) == "double"
    assert bson_type(datetime.now()) == "date" and bson_type(None) == "null"
    assert bson_type(Decimal128("1.5")) == "decimal"
    assert bson_type([1, "a"]) == "array<int|string>" and bson_type([]) == "array"


def test_infer_fields_nested_optional_and_mixed():
    docs = [
        {"_id": 1, "name": "a", "address": {"city": "X", "zip": 1}, "age": 3},
        {"_id": 2, "name": "b", "address": {"city": "Y"}, "age": None},
        {"_id": 3, "name": 5},
    ]
    cols = {c.name: c for c in infer_fields(docs)}
    assert cols["_id"].primary_key and not cols["_id"].nullable
    assert cols["name"].type == "int | string"
    assert cols["address.city"].nullable  # missing in doc 3
    assert cols["address.zip"].nullable
    assert cols["age"].nullable  # null / missing


# --- error classification -----------------------------------------------------


def test_classify_walks_exception_chain():
    class Wrapper(Exception):
        pass

    inner = ConnectionRefusedError("secret-host:5432 refused")
    outer = Wrapper("postgresql://u:pw@host/db failed")
    outer.__cause__ = inner
    assert classify(outer) == FailureKind.UNREACHABLE
    assert classify(TimeoutError()) == FailureKind.TIMEOUT
    assert classify(ssl.SSLError("bad cert")) == FailureKind.TLS
    assert classify(ValueError("anything else")) == FailureKind.UNKNOWN


def test_public_messages_never_contain_driver_text():
    err = ConnectorError(classify(ConnectionRefusedError("10.0.0.5:5432")))
    assert "10.0.0.5" not in err.public_message


def test_driver_specific_classification():
    import asyncpg
    import pymysql.err
    from pymongo import errors as mongo

    assert classify(asyncpg.InvalidPasswordError("x")) == FailureKind.AUTH
    assert classify(asyncpg.InvalidCatalogNameError("x")) == FailureKind.DATABASE_NOT_FOUND
    assert classify(pymysql.err.OperationalError(1045, "denied")) == FailureKind.AUTH
    assert classify(pymysql.err.OperationalError(1049, "unknown db")) == FailureKind.DATABASE_NOT_FOUND
    assert classify(mongo.OperationFailure("auth failed", code=18)) == FailureKind.AUTH
    assert classify(mongo.ServerSelectionTimeoutError("x")) == FailureKind.UNREACHABLE


# --- connector manager -------------------------------------------------------


class Closable:
    def __init__(self):
        self.closed = False

    async def close(self):
        self.closed = True


async def test_manager_caches_evicts_lru_and_closes():
    mgr = ConnectorManager(max_size=2, idle_seconds=600)
    ids = [uuid.uuid4() for _ in range(3)]
    made = []

    def factory_for():
        async def f():
            c = Closable()
            made.append(c)
            return c

        return f

    a = await mgr.get(ids[0], factory_for())
    assert await mgr.get(ids[0], factory_for()) is a and len(made) == 1  # cached
    await mgr.get(ids[1], factory_for())
    await asyncio.sleep(0.05)
    await mgr.get(ids[0], factory_for())  # touch a so b is the LRU
    await mgr.get(ids[2], factory_for())  # exceeds max -> evict LRU (ids[1])
    assert len(mgr) == 2 and made[1].closed and not a.closed
    await mgr.evict(ids[0])
    assert a.closed and len(mgr) == 1
    await mgr.close_all()
    assert len(mgr) == 0 and all(c.closed for c in made)


async def test_manager_drops_idle_connectors():
    mgr = ConnectorManager(max_size=5, idle_seconds=0)
    first = uuid.uuid4()
    c = await mgr.get(first, lambda: _make(Closable()))
    await asyncio.sleep(0.05)
    await mgr.get(uuid.uuid4(), lambda: _make(Closable()))
    assert c.closed and first not in mgr._items


async def _make(x):
    return x
