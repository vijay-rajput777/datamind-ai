"""Pure-ASGI middleware: request ids and Redis-backed rate limiting."""

import hashlib
import json
import logging
import uuid

from starlette.datastructures import Headers
from starlette.requests import HTTPConnection
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.http import client_ip
from app.core.logging import request_id_var
from app.core.redis import FixedWindowLimiter

logger = logging.getLogger("datamind.http")


class RequestIdMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        incoming = Headers(scope=scope).get("x-request-id", "")
        rid = incoming if 0 < len(incoming) <= 64 and incoming.isascii() and incoming.isprintable() else uuid.uuid4().hex
        token = request_id_var.set(rid)

        async def send_with_id(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", []).append((b"x-request-id", rid.encode()))
            await send(message)

        try:
            await self.app(scope, receive, send_with_id)
        finally:
            request_id_var.reset(token)


SECURITY_HEADERS = [
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"cache-control", b"no-store"),
    (b"content-security-policy", b"default-src 'none'; frame-ancestors 'none'"),
]


class SecurityHeadersMiddleware:
    """Adds conservative response headers; this API serves JSON only."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)

        async def send_secure(message):
            if message["type"] == "http.response.start":
                present = {k.lower() for k, _ in message.get("headers", [])}
                message.setdefault("headers", []).extend(h for h in SECURITY_HEADERS if h[0] not in present)
            await send(message)

        await self.app(scope, receive, send_secure)


class RateLimitMiddleware:
    """Fixed-window limit per credential (hashed) or per client IP when anonymous."""

    def __init__(self, app: ASGIApp, protected_prefix: str = "/graphql") -> None:
        self.app = app
        self.prefix = protected_prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(self.prefix):
            return await self.app(scope, receive, send)

        state = scope["app"].state
        settings = state.settings
        conn = HTTPConnection(scope)
        cred = conn.headers.get("x-api-key") or conn.headers.get("authorization")
        if cred:
            ident = "c:" + hashlib.sha256(cred.encode()).hexdigest()[:32]
        else:
            ident = "ip:" + (client_ip(conn, settings.trust_proxy_headers) or "unknown")

        try:
            result = await FixedWindowLimiter(state.redis).hit(ident, settings.rate_limit_per_minute, 60)
        except Exception:
            logger.exception("Rate limiter unavailable")
            if not settings.rate_limit_fail_open:
                return await _json(send, 503, "SERVICE_UNAVAILABLE", "Rate limiter unavailable", {})
            return await self.app(scope, receive, send)

        if not result.allowed:
            return await _json(
                send, 429, "RATE_LIMITED", "Rate limit exceeded", {"Retry-After": str(result.retry_after)}, retryable=True
            )
        await self.app(scope, receive, send)


async def _json(send: Send, status: int, code: str, message: str, headers: dict[str, str], retryable: bool = False):
    body = json.dumps({"errors": [{"message": message, "extensions": {"code": code, "retryable": retryable}}]}).encode()
    raw = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
    raw += [(k.lower().encode(), v.encode()) for k, v in headers.items()]
    await send({"type": "http.response.start", "status": status, "headers": raw})
    await send({"type": "http.response.body", "body": body})


class _BodyTooLarge(Exception):
    pass


class BodyLimitMiddleware:
    """Reject oversized request bodies before they are buffered: JSON queries are capped small,
    multipart uploads at the configured file limit plus form overhead."""

    JSON_LIMIT = 1024 * 1024
    MULTIPART_OVERHEAD = 1024 * 1024

    def __init__(self, app: ASGIApp, protected_prefix: str = "/graphql") -> None:
        self.app = app
        self.prefix = protected_prefix

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].startswith(self.prefix):
            return await self.app(scope, receive, send)
        headers = Headers(scope=scope)
        multipart = headers.get("content-type", "").lower().startswith("multipart/form-data")
        limit = scope["app"].state.settings.max_upload_mb * 1024 * 1024 + self.MULTIPART_OVERHEAD if multipart else self.JSON_LIMIT

        declared = headers.get("content-length")
        if declared and declared.isdigit() and int(declared) > limit:
            return await _json(send, 413, "PAYLOAD_TOO_LARGE", "Request body is too large", {})

        received = 0
        started = False

        async def counting_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise _BodyTooLarge
            return message

        async def tracking_send(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, counting_receive, tracking_send)
        except _BodyTooLarge:
            if not started:
                await _json(send, 413, "PAYLOAD_TOO_LARGE", "Request body is too large", {})
