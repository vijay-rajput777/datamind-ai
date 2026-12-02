import ssl

from app.connectors.types import SslMode


def ssl_context(mode: SslMode) -> ssl.SSLContext | None:
    """None for DISABLE; unverified-but-encrypted for REQUIRE; fully verified for VERIFY_FULL."""
    if mode == SslMode.DISABLE:
        return None
    ctx = ssl.create_default_context()
    if mode == SslMode.REQUIRE:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    return ctx


def connect_host(mode: SslMode, hostname: str, pinned_ip: str) -> str:
    """Pin to the validated IP, except with VERIFY_FULL where the certificate must match the
    hostname (and the certificate check itself defeats DNS rebinding)."""
    return hostname if mode == SslMode.VERIFY_FULL else pinned_ip
