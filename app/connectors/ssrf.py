"""SSRF guard for user-supplied database destinations.

resolve_target() validates host and port, resolves DNS itself, requires EVERY resolved
address to be acceptable, and returns the concrete IP to connect to. Connecting to that IP
(not the hostname) closes the DNS-rebinding window between check and use.
"""

import asyncio
import ipaddress
import re
import socket
from dataclasses import dataclass

from app.connectors.errors import BlockedDestinationError
from app.core.config import Settings

_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9\-.]{0,251}[a-z0-9])?$")
_NAT64 = ipaddress.ip_network("64:ff9b::/96")
DNS_TIMEOUT_SECONDS = 5


@dataclass(frozen=True)
class ResolvedTarget:
    host: str  # normalised hostname as supplied
    ip: str  # validated address to connect to
    port: int


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if ip.ipv4_mapped:
        return ip.ipv4_mapped
    if ip.sixtofour:
        return ip.sixtofour
    if ip.teredo:
        return ip.teredo[1]
    if ip in _NAT64:
        return ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
    return None


def _addresses_to_check(ip: ipaddress._BaseAddress) -> list[ipaddress._BaseAddress]:
    out = [ip]
    if isinstance(ip, ipaddress.IPv6Address):
        inner = _embedded_ipv4(ip)
        if inner is not None:
            out.append(inner)
    return out


def _parse_list(entries: list[str]) -> tuple[set[str], list]:
    names: set[str] = set()
    nets: list = []
    for raw in entries:
        e = raw.strip().lower()
        if not e:
            continue
        try:
            nets.append(ipaddress.ip_network(e, strict=False))
        except ValueError:
            names.add(e)
    return names, nets


def _ip_in(ip, nets) -> bool:
    return any(a.version == n.version and a in n for a in _addresses_to_check(ip) for n in nets)


def normalise_host(host: str) -> str:
    h = host.strip().lower().strip("[]")
    if not h or len(h) > 253:
        raise BlockedDestinationError()
    try:
        ipaddress.ip_address(h)
        return h
    except ValueError:
        pass
    if not _HOST_RE.match(h) or ".." in h:
        raise BlockedDestinationError()
    return h.rstrip(".")


async def _resolve(host: str, port: int) -> list[ipaddress._BaseAddress]:
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    try:
        infos = await asyncio.wait_for(loop.getaddrinfo(host, port, type=socket.SOCK_STREAM), DNS_TIMEOUT_SECONDS)
    except (OSError, TimeoutError):
        raise BlockedDestinationError() from None
    ips = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0].split("%")[0])
        if ip not in ips:
            ips.append(ip)
    return ips


async def resolve_target(host: str, port: int, settings: Settings) -> ResolvedTarget:
    """Raise BlockedDestinationError unless the destination is permitted."""
    host = normalise_host(host)
    if port not in settings.allowed_db_ports:
        raise BlockedDestinationError()

    deny_names, deny_nets = _parse_list(settings.db_host_denylist)
    allow_names, allow_nets = _parse_list(settings.db_host_allowlist)
    if host in deny_names:
        raise BlockedDestinationError()

    ips = await _resolve(host, port)
    if not ips:
        raise BlockedDestinationError()
    if any(_ip_in(ip, deny_nets) for ip in ips):
        raise BlockedDestinationError()

    if allow_names or allow_nets:
        # Operator-curated list: only listed destinations, and listing one permits private IPs.
        host_listed = host in allow_names
        if not host_listed and not all(_ip_in(ip, allow_nets) or str(ip) in allow_names for ip in ips):
            raise BlockedDestinationError()
    elif not settings.allow_private_db_hosts:
        for ip in ips:
            if not all(a.is_global and not a.is_multicast for a in _addresses_to_check(ip)):
                raise BlockedDestinationError()

    ips.sort(key=lambda i: i.version)  # prefer IPv4
    return ResolvedTarget(host=host, ip=str(ips[0]), port=port)
