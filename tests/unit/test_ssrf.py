import ipaddress

import pytest

from app.connectors import ssrf
from app.connectors.errors import BlockedDestinationError
from tests.conftest import make_settings

STRICT = dict(allow_private_db_hosts=False)


def fake_dns(monkeypatch, *addrs: str):
    async def _resolve(host, port):
        return [ipaddress.ip_address(a) for a in addrs]

    monkeypatch.setattr(ssrf, "_resolve", _resolve)


async def ok(host="db.example.com", port=5432, **kw):
    return await ssrf.resolve_target(host, port, make_settings(**{**STRICT, **kw}))


async def blocked(host="db.example.com", port=5432, **kw):
    with pytest.raises(BlockedDestinationError):
        await ssrf.resolve_target(host, port, make_settings(**{**STRICT, **kw}))


async def test_public_address_allowed_and_pinned(monkeypatch):
    fake_dns(monkeypatch, "93.184.216.34")
    t = await ok()
    assert (t.ip, t.port, t.host) == ("93.184.216.34", 5432, "db.example.com")


@pytest.mark.parametrize(
    "addr",
    [
        "127.0.0.1", "10.1.2.3", "172.16.0.9", "192.168.1.1", "169.254.169.254", "100.64.0.1", "0.0.0.0",
        "224.0.0.1", "::1", "fe80::1", "fc00::1", "::ffff:127.0.0.1", "::ffff:10.0.0.1", "64:ff9b::a00:1",
        "2002:7f00:1::1", "::",
    ],
)
async def test_non_public_addresses_blocked(monkeypatch, addr):
    fake_dns(monkeypatch, addr)
    await blocked()


async def test_mixed_answer_is_blocked(monkeypatch):
    # A hostname that resolves to a public AND a private address must not be accepted.
    fake_dns(monkeypatch, "93.184.216.34", "10.0.0.5")
    await blocked()


async def test_ip_literals_checked_without_dns():
    await blocked(host="127.0.0.1")
    await blocked(host="[::1]")
    await blocked(host="169.254.169.254")
    await blocked(host="localhost")  # resolves to loopback


@pytest.mark.parametrize("host", ["", " ", "a b", "evil.com/../x", "db..example.com", "-bad.com", "x" * 300, "db.example.com\n", "user@host"])
async def test_malformed_hosts_blocked(host):
    await blocked(host=host)


@pytest.mark.parametrize("port", [22, 80, 6379, 5433, 0, 65535])
async def test_disallowed_ports(monkeypatch, port):
    fake_dns(monkeypatch, "93.184.216.34")
    await blocked(port=port)


async def test_custom_allowed_ports(monkeypatch):
    fake_dns(monkeypatch, "93.184.216.34")
    assert (await ok(port=15432, allowed_db_ports=[15432])).port == 15432


async def test_private_allowed_only_when_enabled(monkeypatch):
    fake_dns(monkeypatch, "10.0.0.5")
    await blocked()
    assert (await ok(allow_private_db_hosts=True)).ip == "10.0.0.5"


async def test_denylist_wins_even_with_private_allowed(monkeypatch):
    fake_dns(monkeypatch, "93.184.216.34")
    await blocked(db_host_denylist=["db.example.com"])
    await blocked(db_host_denylist=["93.184.216.0/24"])
    fake_dns(monkeypatch, "10.0.0.5")
    await blocked(allow_private_db_hosts=True, db_host_denylist=["10.0.0.0/8"])


async def test_allowlist_restricts_and_permits_private(monkeypatch):
    fake_dns(monkeypatch, "10.0.0.5")
    assert (await ok(db_host_allowlist=["10.0.0.0/24"])).ip == "10.0.0.5"  # operator-approved private range
    assert (await ok(host="internal-db", db_host_allowlist=["internal-db"])).ip == "10.0.0.5"
    await blocked(db_host_allowlist=["192.0.2.0/24"])  # not on the list
    fake_dns(monkeypatch, "93.184.216.34")
    await blocked(db_host_allowlist=["internal-db"])  # public host not on the list


async def test_prefers_ipv4(monkeypatch):
    fake_dns(monkeypatch, "2606:2800:220:1:248:1893:25c8:1946", "93.184.216.34")
    assert (await ok()).ip == "93.184.216.34"


async def test_dns_failure_is_blocked_not_leaked():
    # .invalid is guaranteed never to resolve
    await blocked(host="no-such-host.invalid")
