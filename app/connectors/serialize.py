"""Make database values JSON-safe and bounded."""

import base64
import datetime as dt
import decimal
import uuid

MAX_CELL_CHARS = 2000


def jsonable(value, depth: int = 0):
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if value == value and value not in (float("inf"), float("-inf")) else None
    if isinstance(value, decimal.Decimal):
        return str(value)  # exact; floats would lose precision for money
    if isinstance(value, (dt.datetime, dt.date, dt.time)):
        return value.isoformat()
    if isinstance(value, dt.timedelta):
        return value.total_seconds()
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return f"<binary {len(raw)} bytes>" if len(raw) > 64 else base64.b64encode(raw).decode()
    if isinstance(value, str):
        return value if len(value) <= MAX_CELL_CHARS else value[:MAX_CELL_CHARS] + "…"
    if depth < 6 and isinstance(value, dict):
        return {str(k): jsonable(v, depth + 1) for k, v in list(value.items())[:100]}
    if depth < 6 and isinstance(value, (list, tuple, set)):
        return [jsonable(v, depth + 1) for v in list(value)[:100]]
    return jsonable(str(value), depth + 1) if depth < 6 else "<value>"
