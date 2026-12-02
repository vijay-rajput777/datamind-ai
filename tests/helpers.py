"""Test helpers: a SQLite-backed connector that runs the REAL discovery code path."""

import sqlite3
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.connectors.base import SqlAlchemyConnector
from app.connectors.errors import ConnectorError, FailureKind
from app.connectors.types import ConnectionParams, PermissionReport
from app.core.config import Settings

SHOP_DDL = """
CREATE TABLE customers (id INTEGER PRIMARY KEY, name TEXT NOT NULL, email TEXT);
CREATE TABLE orders (
    id INTEGER PRIMARY KEY,
    customer_id INTEGER NOT NULL REFERENCES customers(id),
    total NUMERIC
);
CREATE TABLE order_items (id INTEGER PRIMARY KEY, order_id INTEGER, sku TEXT);
CREATE VIEW order_totals AS SELECT customer_id, SUM(total) AS spent FROM orders GROUP BY customer_id;
"""


def make_shop_db(path: Path) -> str:
    con = sqlite3.connect(path)
    con.executescript(SHOP_DDL)
    con.commit()
    con.close()
    return str(path)


class SqliteConnector(SqlAlchemyConnector):
    """Not a mock: it reflects a real database file through the same code as Postgres/MySQL."""

    db_path: str = ""
    dialect = "sqlite"
    report = PermissionReport(read_only=True)
    fail_with: FailureKind | None = None

    def _build_engine(self) -> AsyncEngine:
        return create_async_engine(f"sqlite+aiosqlite:///{self.db_path}")

    def _schemas_to_inspect(self, insp):
        return [None]

    async def ping(self) -> float:
        if self.fail_with:
            raise ConnectorError(self.fail_with)
        return await super().ping()

    async def check_permissions(self) -> PermissionReport:
        return self.report


def sqlite_factory(path: str, report: PermissionReport | None = None, fail_with: FailureKind | None = None):
    cls = type("BoundSqliteConnector", (SqliteConnector,), {"db_path": path, "fail_with": fail_with})
    if report is not None:
        cls.report = report

    def factory(params: ConnectionParams, settings: Settings) -> SqliteConnector:
        return cls(params, settings)

    return factory
