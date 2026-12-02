import pytest

from app.connectors.types import ConnectionParams, ConnectionType
from tests.conftest import make_settings
from tests.helpers import SqliteConnector, make_shop_db, sqlite_factory


@pytest.fixture
async def connector(tmp_path):
    path = make_shop_db(tmp_path / "shop.db")
    params = ConnectionParams(ConnectionType.POSTGRESQL, "h", 5432, "shop", "u", "p")
    c = sqlite_factory(path)(params, make_settings())
    yield c
    await c.close()


async def test_ping(connector):
    assert await connector.ping() >= 0


async def test_discovers_tables_columns_keys_and_views(connector):
    meta = await connector.discover_schema()
    by_name = {t.name: t for t in meta.tables}
    assert set(by_name) == {"customers", "orders", "order_items", "order_totals"}
    assert by_name["order_totals"].kind == "VIEW" and by_name["orders"].kind == "TABLE"

    orders = by_name["orders"]
    assert orders.primary_key == ["id"]
    cols = {c.name: c for c in orders.columns}
    assert cols["id"].primary_key and not cols["customer_id"].nullable and cols["total"].nullable
    assert "INT" in cols["customer_id"].type.upper()
    assert [(f.columns, f.ref_table, f.ref_columns) for f in orders.foreign_keys] == [(["customer_id"], "customers", ["id"])]


async def test_declared_and_inferred_relationships(connector):
    meta = await connector.discover_schema()
    rels = {(r.from_table, tuple(r.from_columns), r.to_table, r.inferred) for r in meta.relationships}
    assert ("orders", ("customer_id",), "customers", False) in rels  # declared FK
    assert ("order_items", ("order_id",), "orders", True) in rels  # no FK: inferred from name
    assert not any(r[0] == "orders" and r[3] for r in rels)  # declared one is not duplicated as inferred


async def test_table_limit_truncates(tmp_path):
    path = make_shop_db(tmp_path / "shop.db")
    params = ConnectionParams(ConnectionType.POSTGRESQL, "h", 5432, "shop", "u", "p")
    c = sqlite_factory(path)(params, make_settings(schema_max_tables=2))
    try:
        meta = await c.discover_schema()
    finally:
        await c.close()
    assert len(meta.tables) == 2 and meta.truncated


async def test_discovery_reads_no_row_data(tmp_path):
    import sqlite3

    path = make_shop_db(tmp_path / "shop.db")
    con = sqlite3.connect(path)
    con.execute("INSERT INTO customers(name, email) VALUES ('Zed Secretname', 'zed@secret.example')")
    con.commit()
    con.close()
    params = ConnectionParams(ConnectionType.POSTGRESQL, "h", 5432, "shop", "u", "p")
    c = sqlite_factory(path)(params, make_settings())
    try:
        blob = str((await c.discover_schema()).to_dict())
    finally:
        await c.close()
    assert "Secretname" not in blob and "secret.example" not in blob


async def test_unreachable_file_maps_to_connector_error(tmp_path):
    from app.connectors.errors import ConnectorError

    params = ConnectionParams(ConnectionType.POSTGRESQL, "h", 5432, "shop", "u", "p")
    c = sqlite_factory(str(tmp_path / "missing" / "nope.db"))(params, make_settings())
    try:
        with pytest.raises(ConnectorError) as ei:
            await c.discover_schema()
    finally:
        await c.close()
    assert str(tmp_path) not in ei.value.public_message
    assert isinstance(c, SqliteConnector)
