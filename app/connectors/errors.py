"""Connector errors. Messages are deliberately coarse: raw driver errors can leak hostnames,
connection strings or internal network topology (a port-scanning oracle), so they are
classified and never forwarded to clients."""

import asyncio
import ssl
from enum import StrEnum


class FailureKind(StrEnum):
    AUTH = "AUTH"
    TIMEOUT = "TIMEOUT"
    UNREACHABLE = "UNREACHABLE"
    TLS = "TLS"
    DATABASE_NOT_FOUND = "DATABASE_NOT_FOUND"
    BLOCKED = "BLOCKED"
    UNKNOWN = "UNKNOWN"


PUBLIC_MESSAGES = {
    FailureKind.AUTH: "Authentication failed. Check the username and password.",
    FailureKind.TIMEOUT: "The connection timed out.",
    FailureKind.UNREACHABLE: "Could not reach the database server.",
    FailureKind.TLS: "TLS negotiation failed. Check the SSL mode.",
    FailureKind.DATABASE_NOT_FOUND: "The database was not found or is not accessible to this account.",
    FailureKind.BLOCKED: "This destination host or port is not allowed.",
    FailureKind.UNKNOWN: "Could not connect to the database.",
}


class ConnectorError(Exception):
    def __init__(self, kind: FailureKind) -> None:
        super().__init__(kind.value)
        self.kind = kind

    @property
    def public_message(self) -> str:
        return PUBLIC_MESSAGES[self.kind]


class BlockedDestinationError(ConnectorError):
    def __init__(self) -> None:
        super().__init__(FailureKind.BLOCKED)


def _classify_one(exc: BaseException) -> FailureKind | None:
    if isinstance(exc, ConnectorError):
        return exc.kind
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError)):
        return FailureKind.TIMEOUT
    if isinstance(exc, ssl.SSLError):
        return FailureKind.TLS
    if isinstance(exc, OSError):  # includes ConnectionRefusedError and socket.gaierror
        return FailureKind.UNREACHABLE

    try:
        import asyncpg

        if isinstance(exc, (asyncpg.InvalidPasswordError, asyncpg.InvalidAuthorizationSpecificationError)):
            return FailureKind.AUTH
        if isinstance(exc, asyncpg.InvalidCatalogNameError):
            return FailureKind.DATABASE_NOT_FOUND
    except ImportError:  # pragma: no cover
        pass
    try:
        import pymysql.err as myerr

        if isinstance(exc, myerr.OperationalError) and exc.args:
            code = exc.args[0]
            if code in (1044, 1045):
                return FailureKind.AUTH
            if code == 1049:
                return FailureKind.DATABASE_NOT_FOUND
            if code in (2003, 2005, 2006, 2013):
                return FailureKind.UNREACHABLE
            if code == 2026:
                return FailureKind.TLS
    except ImportError:  # pragma: no cover
        pass
    try:
        from pymongo import errors as mongo

        if isinstance(exc, mongo.OperationFailure) and exc.code in (13, 18):
            return FailureKind.AUTH
        if isinstance(exc, mongo.ServerSelectionTimeoutError):
            return FailureKind.UNREACHABLE
        if isinstance(exc, mongo.ConnectionFailure):
            return FailureKind.UNREACHABLE
    except ImportError:  # pragma: no cover
        pass
    return None


def classify(exc: BaseException) -> FailureKind:
    """Walk the exception chain (SQLAlchemy wraps driver errors) and map to a coarse kind."""
    seen: set[int] = set()
    stack: list[BaseException | None] = [exc]
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        kind = _classify_one(cur)
        if kind is not None:
            return kind
        stack.extend([getattr(cur, "orig", None), cur.__cause__, cur.__context__])
    return FailureKind.UNKNOWN


def to_connector_error(exc: BaseException) -> ConnectorError:
    return exc if isinstance(exc, ConnectorError) else ConnectorError(classify(exc))


class QueryFailed(Exception):
    """A query the connector ran (or tried to run) failed. `detail` is for the repair loop and logs only,
    never for clients: it is database-server text, bounded and stripped of newlines."""

    def __init__(self, timed_out: bool, detail: str = "") -> None:
        super().__init__("timeout" if timed_out else "failed")
        self.timed_out = timed_out
        self.detail = " ".join(detail.split())[:300]


_TIMEOUT_HINTS = ("timeout", "timed out", "canceling statement", "max_statement_time", "maximum statement execution time", "interrupted")


def to_query_failed(exc: BaseException) -> QueryFailed:
    if isinstance(exc, QueryFailed):
        return exc
    text = str(getattr(exc, "orig", None) or exc)
    timed_out = isinstance(exc, (TimeoutError, asyncio.TimeoutError)) or any(h in text.lower() for h in _TIMEOUT_HINTS)
    return QueryFailed(timed_out, text)
