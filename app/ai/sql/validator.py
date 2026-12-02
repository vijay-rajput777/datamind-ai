"""Read-only SQL validation. Model-written SQL is untrusted input and is never executed as given.

Defence in depth: this validator (parse, structure, allow-listed tables, forbidden functions, forced
LIMIT) sits in front of connector-level read-only sessions, statement timeouts and read-only DB
accounts. Any one of them failing must not be enough to cause a write.
"""

from dataclasses import dataclass

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError

from app.connectors.types import SchemaMetadata
from app.core.errors import DataMindError

SYSTEM_SCHEMAS = {"information_schema", "pg_catalog", "pg_toast", "mysql", "performance_schema", "sys", "sqlite_master"}
FORBIDDEN_FUNCTIONS = {
    "pg_sleep", "pg_sleep_for", "pg_sleep_until", "sleep", "benchmark", "load_file", "set_config", "current_setting",
    "lo_import", "lo_export", "lo_open", "lo_create", "lo_unlink", "dblink", "dblink_exec", "query_to_xml",
    "database_to_xml", "xpath", "version", "current_user", "session_user", "inet_server_addr", "inet_client_addr",
    "get_lock", "release_lock", "load_extension", "readfile", "writefile",
}
FORBIDDEN_PREFIXES = ("pg_", "lo_", "dblink", "txid_", "xp_", "sp_", "sys_")
# nodes that mean "not a plain read"
_BAD_NODES = tuple(
    getattr(exp, n)
    for n in (
        "DML", "DDL", "Command", "Into", "Lock", "Set", "Copy", "Transaction", "Commit", "Rollback", "Use",
        "Pragma", "Describe", "Show", "Kill", "Declare", "Execute", "LoadData", "Analyze", "Grant", "Merge",
        "TruncateTable", "Return",
    )
    if hasattr(exp, n)
)


class QueryRejected(DataMindError):
    code = "QUERY_REJECTED"


@dataclass(frozen=True)
class ValidatedSql:
    sql: str  # normalised, LIMIT-bounded, ready to run
    tables: tuple[str, ...]


def _reject(reason: str) -> QueryRejected:
    return QueryRejected(f"The generated query was rejected: {reason}")


def _int_value(node: exp.Expression | None) -> int | None:
    if isinstance(node, exp.Limit):
        node = node.expression
    if isinstance(node, exp.Literal) and not node.is_string:
        try:
            return int(node.this)
        except ValueError:
            return None
    return None


def validate_sql(sql: str, dialect: str, schema: SchemaMetadata, max_rows: int, extra_schemas: set[str] | None = None) -> ValidatedSql:
    sql = (sql or "").strip().rstrip(";").strip()
    if not sql or len(sql) > 20_000:
        raise _reject("empty or too long")
    try:
        statements = sqlglot.parse(sql, read=dialect)
    except SqlglotError:
        raise _reject("it is not valid SQL for this database") from None
    statements = [s for s in statements if s is not None]
    if len(statements) != 1:
        raise _reject("exactly one statement is allowed")
    root = statements[0]
    if not isinstance(root, (exp.Select, exp.SetOperation)):
        raise _reject("only SELECT statements are allowed")
    for node in root.walk():
        if isinstance(node, _BAD_NODES):
            raise _reject("it contains a non-read operation")
        if isinstance(node, exp.Func):
            name = (node.name if isinstance(node, exp.Anonymous) else node.sql_name()).lower()
            if name in FORBIDDEN_FUNCTIONS or name.startswith(FORBIDDEN_PREFIXES):
                raise _reject(f"function `{name}` is not allowed")
        if isinstance(node, (exp.Placeholder, exp.Parameter)):
            raise _reject("parameters are not allowed")

    ctes = {c.alias_or_name.lower() for c in root.find_all(exp.CTE)}
    known: dict[str, set[str | None]] = {}
    for t in schema.tables:
        known.setdefault(t.name.lower(), set()).add(t.schema)
    allowed_schemas = {None} | {s.lower() for s in (extra_schemas or set())}
    used: list[str] = []
    for table in root.find_all(exp.Table):
        name = table.name.lower()
        if not name or (name in ctes and not table.db):
            continue
        db = table.db.lower() if table.db else None
        if db in SYSTEM_SCHEMAS or name in SYSTEM_SCHEMAS or name.startswith(("pg_", "sqlite_")):
            raise _reject("system tables are not accessible")
        if name not in known:
            raise _reject(f"unknown table `{table.name}`")
        schemas = {s.lower() for s in known[name] if s}
        if db is not None and db not in schemas and db not in allowed_schemas:
            raise _reject(f"unknown schema for table `{table.name}`")
        used.append(name)

    if isinstance(root, exp.Select):
        current = _int_value(root.args.get("limit"))
        if current is None or current > max_rows:
            root = root.limit(max_rows)
    else:
        root = exp.select("*").from_(exp.Subquery(this=root, alias=exp.TableAlias(this=exp.to_identifier("_q")))).limit(max_rows)
    return ValidatedSql(root.sql(dialect=dialect), tuple(dict.fromkeys(used)))
