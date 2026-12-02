from starlette.requests import HTTPConnection


def client_ip(conn: HTTPConnection, trust_proxy_headers: bool) -> str | None:
    if trust_proxy_headers:
        forwarded = conn.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[0].strip()
    return conn.client.host if conn.client else None
