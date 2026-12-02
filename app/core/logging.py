"""JSON logging with request-id correlation and secret redaction."""

import json
import logging
import re
from contextvars import ContextVar
from datetime import UTC, datetime

request_id_var: ContextVar[str | None] = ContextVar("request_id", default=None)

_REDACTIONS = [
    # scheme://user:password@host
    (re.compile(r"([a-z][a-z0-9+.\-]*://[^:/\s@]+:)[^@\s]+(@)", re.I), r"\1***\2"),
    # Authorization / bearer tokens
    (re.compile(r"(bearer\s+)[A-Za-z0-9._\-]+", re.I), r"\1***"),
    # DataMind API keys
    (re.compile(r"\bdm_[A-Za-z0-9_\-]{20,}"), "dm_***"),
    # key=value / "key": "value" style secrets
    (
        re.compile(r"""(["']?(?:password|passwd|secret|token|api[_-]?key|authorization)["']?\s*[:=]\s*)(["']?)[^\s,"'}]+""", re.I),
        r"\1\2***",
    ),
]


def redact(text: str) -> str:
    for pattern, repl in _REDACTIONS:
        text = pattern.sub(repl, text)
    return text


class RedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        record.msg = redact(record.getMessage())
        record.args = None
        return True


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": request_id_var.get(),
        }
        if record.exc_info:
            data["exception"] = redact(self.formatException(record.exc_info))
        for key, value in getattr(record, "extra_fields", {}).items():
            data[key] = value
        return json.dumps(data, default=str)


def configure_logging(level: str = "INFO") -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    handler.addFilter(RedactingFilter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    # Driver/ORM loggers can emit connection strings at DEBUG.
    for noisy in ("sqlalchemy.engine", "asyncpg"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
