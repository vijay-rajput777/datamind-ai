import re

import aiomysql
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.connectors.base import SqlAlchemyConnector
from app.connectors.errors import to_connector_error
from app.connectors.ssrf import resolve_target
from app.connectors.tls import connect_host, ssl_context
from app.connectors.types import PermissionReport

WRITE_PRIVILEGES = frozenset(
    {
        "ALL PRIVILEGES", "ALL", "INSERT", "UPDATE", "DELETE", "CREATE", "DROP", "ALTER", "FILE", "SUPER",
        "CREATE ROUTINE", "ALTER ROUTINE", "CREATE VIEW", "TRIGGER", "EVENT", "CREATE USER", "GRANT OPTION",
        "SHUTDOWN", "PROCESS", "RELOAD",
    }
)
_GRANT_RE = re.compile(r"^GRANT\s+(?P<privs>.+?)\s+ON\s+", re.IGNORECASE)


def parse_mysql_grants(grants: list[str]) -> PermissionReport:
    """Pure function over `SHOW GRANTS` output so it can be tested without a server."""
    found: set[str] = set()
    for line in grants:
        m = _GRANT_RE.match(line.strip())
        if not m:
            continue  # e.g. role grants, which we cannot resolve here
        for priv in m.group("privs").split(","):
            name = re.sub(r"\(.*\)", "", priv).strip().upper()  # drop column lists
            if name in WRITE_PRIVILEGES:
                found.add(name)
    warnings = [f"The account holds write/administrative privileges: {', '.join(sorted(found))}."] if found else []
    return PermissionReport(read_only=not found, warnings=warnings)


class MySQLConnector(SqlAlchemyConnector):
    dialect = "mysql"
    SYSTEM_SCHEMAS = frozenset({"information_schema", "mysql", "performance_schema", "sys"})

    def _schemas_to_inspect(self, insp):
        return [None]  # MySQL "database" == schema; reflect the connected one only

    def _build_engine(self) -> AsyncEngine:
        p, s = self.params, self.settings

        async def creator():
            target = await resolve_target(p.host, p.port, s)
            conn = await aiomysql.connect(
                host=connect_host(p.ssl_mode, target.host, target.ip),
                port=target.port,
                user=p.username,
                password=p.password,
                db=p.database,
                ssl=ssl_context(p.ssl_mode),
                connect_timeout=s.connect_timeout_seconds,
                charset="utf8mb4",
                autocommit=False,
            )
            try:
                async with conn.cursor() as cur:
                    await cur.execute("SET SESSION TRANSACTION READ ONLY")
                    try:
                        await cur.execute(f"SET SESSION MAX_EXECUTION_TIME={int(s.query_timeout_seconds * 1000)}")
                    except Exception:  # MariaDB uses a different variable (seconds)
                        await cur.execute(f"SET SESSION max_statement_time={int(s.query_timeout_seconds)}")
            except Exception:
                conn.close()
                raise
            return conn

        return create_async_engine(
            "mysql+aiomysql://",
            async_creator=creator,
            pool_size=s.remote_pool_size,
            max_overflow=0,
            pool_pre_ping=True,
            pool_recycle=900,
            pool_timeout=s.connect_timeout_seconds,
        )

    def _fallback_columns(self, conn, schema, name):
        rows = conn.execute(
            text(
                "SELECT column_name, column_type, is_nullable, column_default FROM information_schema.columns "
                "WHERE table_schema = DATABASE() AND table_name = :t ORDER BY ordinal_position"
            ),
            {"t": name},
        ).fetchall()
        if not rows:
            return None
        return [{"name": r[0], "type": r[1], "nullable": r[2] == "YES", "default": r[3]} for r in rows]

    async def check_permissions(self) -> PermissionReport:
        try:
            async with self.engine.connect() as conn:
                rows = (await conn.execute(text("SHOW GRANTS FOR CURRENT_USER()"))).fetchall()
        except Exception as exc:
            raise to_connector_error(exc) from None
        return parse_mysql_grants([str(r[0]) for r in rows])
