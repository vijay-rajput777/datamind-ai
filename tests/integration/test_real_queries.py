"""Query execution against real servers. See test_real_databases.py for how to start them."""

import time

import pytest

from app.ai.sql.mongo import parse_mongo_query
from app.connectors.errors import QueryFailed
from tests.integration.test_real_databases import kind, make, pytestmark  # noqa: F401  (fixture + skip marker)


async def test_execute_read_query_returns_json_safe_rows(kind):
    c = make(kind)
    try:
        meta = await c.discover_schema()
        if kind == "mongo":
            q = parse_mongo_query({"collection": "customers", "operation": "find", "limit": 1}, meta, 10)
            res = await c.execute_mongo(q, 10)
            assert len(res.rows) == 1 and "name" in res.columns
        else:
            res = await c.execute_sql("SELECT id, name FROM customers ORDER BY id", 1)
            assert res.columns == ["id", "name"] and len(res.rows) == 1 and res.truncated is True
            res = await c.execute_sql("SELECT SUM(total) AS s FROM orders", 10)
            assert [str(v) for v in res.rows[0]] in (["35.75"], ["35.75"])  # numeric stays exact, not float
            assert isinstance(res.rows[0][0], str)
    finally:
        await c.close()


@pytest.mark.parametrize("engine", ["pg", "mysql"])
async def test_even_a_write_account_cannot_write_through_execute_sql(engine):
    """Defence in depth: bypass the validator on purpose; the read-only session must still stop it."""
    c = make(engine, "writer", "writer_pw")
    try:
        with pytest.raises(QueryFailed):
            await c.execute_sql("DELETE FROM customers", 10)
        res = await c.execute_sql("SELECT COUNT(*) FROM customers", 10)
        assert res.rows == [[2]]
    finally:
        await c.close()


@pytest.mark.parametrize("engine,sleep_sql", [("pg", "SELECT pg_sleep(30)"), ("mysql", "SELECT SLEEP(30)")])
async def test_statement_timeout_stops_runaway_queries(engine, sleep_sql):
    c = make(engine)
    started = time.monotonic()
    try:
        try:
            res = await c.execute_sql(sleep_sql, 10)
            assert engine == "mysql" and res.rows  # MySQL may return early (interrupted) instead of raising
        except QueryFailed as exc:
            assert exc.timed_out
        assert time.monotonic() - started < 15
    finally:
        await c.close()
