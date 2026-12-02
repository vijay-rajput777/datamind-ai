import datetime as dt
import decimal
import uuid

import pytest

from app.ai.sql.mongo import parse_mongo_query
from app.ai.sql.validator import QueryRejected, validate_sql
from app.connectors.serialize import jsonable
from app.connectors.types import ColumnInfo, SchemaMetadata, TableInfo


def t(name, schema=None):
    return TableInfo(schema, name, columns=[ColumnInfo("id", "int"), ColumnInfo("name", "text")])


META = SchemaMetadata([t("customers"), t("orders"), t("reports", "analytics")])


def ok(sql, dialect="postgres", rows=100):
    return validate_sql(sql, dialect, META, rows, {"shop"}).sql


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM customers",
        "select c.name, count(*) from customers c join orders o on o.id = c.id group by c.name",
        "WITH x AS (SELECT id FROM orders) SELECT * FROM x",
        "SELECT * FROM customers UNION ALL SELECT * FROM orders",
        "SELECT * FROM analytics.reports",
        "SELECT * FROM (SELECT id FROM customers) s",
        "SELECT * FROM customers;",
    ],
)
def test_legit_reads_pass(sql):
    assert ok(sql)


@pytest.mark.parametrize(
    "sql",
    [
        "",
        "   ",
        "not sql at all )(",
        "INSERT INTO customers VALUES (1,'a')",
        "UPDATE customers SET name='x'",
        "DELETE FROM customers",
        "DROP TABLE customers",
        "TRUNCATE customers",
        "CREATE TABLE x (id int)",
        "ALTER TABLE customers ADD COLUMN x int",
        "GRANT ALL ON customers TO public",
        "COPY customers TO '/tmp/x'",
        "SET ROLE admin",
        "SELECT 1; SELECT 2",
        "SELECT * FROM customers; DROP TABLE customers",
        "SELECT * INTO backup FROM customers",
        "SELECT * FROM customers FOR UPDATE",
        "SELECT pg_sleep(10) FROM customers",
        "SELECT pg_read_file('/etc/passwd') FROM customers",
        "SELECT lo_import('/etc/passwd') FROM customers",
        "SELECT set_config('x','y',false) FROM customers",
        "SELECT dblink('host=evil','select 1') FROM customers",
        "SELECT * FROM pg_catalog.pg_shadow",
        "SELECT * FROM information_schema.columns",
        "SELECT * FROM pg_user",
        "SELECT * FROM mysql.user",
        "SELECT * FROM secrets",
        "SELECT * FROM otherdb.customers",
        "WITH d AS (DELETE FROM customers RETURNING *) SELECT * FROM d",
        "SELECT * FROM customers WHERE id = $1",
        "EXPLAIN ANALYZE DELETE FROM customers",
        "SELECT " + "x" * 30_000,
    ],
)
def test_everything_else_is_rejected(sql):
    with pytest.raises(QueryRejected):
        ok(sql)


def test_limit_is_forced_and_clamped():
    assert ok("SELECT * FROM customers").upper().endswith("LIMIT 100")
    assert ok("SELECT * FROM customers LIMIT 5").upper().endswith("LIMIT 5")
    assert ok("SELECT * FROM customers LIMIT 99999").upper().endswith("LIMIT 100")
    assert "LIMIT 100" in ok("SELECT id FROM customers UNION SELECT id FROM orders").upper()


def test_mysql_dialect_specifics():
    assert ok("SELECT * FROM customers", "mysql")
    with pytest.raises(QueryRejected):
        ok("SELECT SLEEP(5) FROM customers", "mysql")
    with pytest.raises(QueryRejected):
        ok("SELECT * FROM customers INTO OUTFILE '/tmp/x'", "mysql")
    with pytest.raises(QueryRejected):
        ok("SELECT BENCHMARK(1000000, MD5('a')) FROM customers", "mysql")


def test_cte_name_cannot_shadow_a_forbidden_table():
    with pytest.raises(QueryRejected):
        ok("WITH x AS (SELECT * FROM secrets) SELECT * FROM x")


# --- mongo -------------------------------------------------------------------


def mq(spec, rows=50):
    return parse_mongo_query(spec, META, rows)


def test_mongo_valid_specs():
    q = mq({"collection": "Customers", "operation": "find", "filter": {"name": {"$regex": "^a"}}, "limit": 10})
    assert q.collection == "customers" and q.limit == 10
    agg = mq('{"collection":"orders","operation":"aggregate","pipeline":[{"$match":{"id":1}},{"$limit":99999},{"$group":{"_id":"$id","n":{"$sum":1}}}]}')
    assert agg.pipeline[-1] == {"$limit": 50} and {"$limit": 99999} not in agg.pipeline  # our cap is authoritative
    assert mq({"collection": "orders", "limit": 10_000}).limit == 50


@pytest.mark.parametrize(
    "spec",
    [
        "not json",
        "[1,2]",
        {"collection": "nope"},
        {"collection": "orders", "operation": "drop"},
        {"collection": "orders", "operation": "find", "filter": {"$where": "sleep(1000)"}},
        {"collection": "orders", "operation": "find", "filter": {"a": {"$function": {"body": "x"}}}},
        {"collection": "orders", "operation": "find", "filter": {"$expr": {"$eq": [1, 1]}}},
        {"collection": "orders", "operation": "aggregate", "pipeline": [{"$out": "stolen"}]},
        {"collection": "orders", "operation": "aggregate", "pipeline": [{"$merge": {"into": "x"}}]},
        {"collection": "orders", "operation": "aggregate", "pipeline": [{"$lookup": {"from": "users", "as": "u"}}]},
        {"collection": "orders", "operation": "aggregate", "pipeline": [{"$match": {}, "$limit": 1}]},
        {"collection": "orders", "operation": "aggregate", "pipeline": [{"$match": {"a": {"$or": [{"$function": 1}]}}}]},
        {"collection": "orders", "filter": "x"},
    ],
)
def test_mongo_dangerous_specs_rejected(spec):
    with pytest.raises(QueryRejected):
        mq(spec)


def test_mongo_nesting_bomb_rejected():
    deep: dict = {}
    cur = deep
    for _ in range(30):
        cur["a"] = {}
        cur = cur["a"]
    with pytest.raises(QueryRejected):
        mq({"collection": "orders", "filter": deep})


# --- serialisation -------------------------------------------------------------


def test_jsonable_is_exact_and_safe():
    assert jsonable(decimal.Decimal("10.50")) == "10.50"
    assert jsonable(dt.datetime(2024, 1, 2, 3, 4)) == "2024-01-02T03:04:00"
    assert jsonable(uuid.UUID(int=1)) == "00000000-0000-0000-0000-000000000001"
    assert jsonable(float("nan")) is None
    assert jsonable(b"\x00" * 100) == "<binary 100 bytes>"
    assert len(jsonable("x" * 10_000)) <= 2001
    assert jsonable({"a": [1, decimal.Decimal(2)]}) == {"a": [1, "2"]}
