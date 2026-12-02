import base64
import uuid

import strawberry

from app.core.errors import ValidationFailedError


@strawberry.type(description="Cursor pagination metadata.")
class PageInfo:
    has_next_page: bool
    end_cursor: str | None


def parse_uuid(value: str, field: str = "id") -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        raise ValidationFailedError(f"Invalid {field}", field=field) from None


def encode_cursor(offset: int) -> str:
    return base64.urlsafe_b64encode(f"o:{offset}".encode()).decode()


def decode_cursor(cursor: str | None) -> int:
    if not cursor:
        return 0
    try:
        kind, _, num = base64.urlsafe_b64decode(cursor.encode()).decode().partition(":")
        offset = int(num)
        if kind != "o" or offset < 0:
            raise ValueError
        return offset
    except (ValueError, UnicodeDecodeError):
        raise ValidationFailedError("Invalid cursor", field="after") from None


def clamp_page_size(first: int, max_size: int) -> int:
    if first < 1:
        raise ValidationFailedError("`first` must be at least 1", field="first")
    return min(first, max_size)


def page_info(offset: int, returned: int, total: int) -> PageInfo:
    end = offset + returned
    return PageInfo(has_next_page=end < total, end_cursor=encode_cursor(end) if returned else None)
