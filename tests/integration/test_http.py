import fakeredis.aioredis
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from tests.conftest import make_settings


async def test_health(client):
    assert (await client.get("/health/live")).json() == {"status": "ok"}
    ready = await client.get("/health/ready")
    assert ready.status_code == 200 and ready.json()["checks"] == {"database": "ok", "redis": "ok"}


async def test_request_id_header(client):
    resp = await client.get("/health/live", headers={"X-Request-ID": "abc-123"})
    assert resp.headers["x-request-id"] == "abc-123"
    assert len((await client.get("/health/live")).headers["x-request-id"]) == 32


async def test_rate_limit_returns_429_per_client():
    settings = make_settings(rate_limit_per_minute=3)
    app = create_app(settings, redis=fakeredis.aioredis.FakeRedis(decode_responses=True))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            body = {"query": "{ __typename }"}
            statuses = [(await c.post("/graphql", json=body)).status_code for _ in range(5)]
            assert statuses == [200, 200, 200, 429, 429]
            limited = await c.post("/graphql", json=body)
            assert limited.headers["retry-after"].isdigit()
            assert limited.json()["errors"][0]["extensions"]["code"] == "RATE_LIMITED"
            # a different credential has its own bucket
            other = await c.post("/graphql", json=body, headers={"X-API-Key": "dm_other"})
            assert other.status_code == 200
            # health endpoints are not rate limited
            assert (await c.get("/health/live")).status_code == 200


async def test_rate_limit_fail_open_and_closed():
    class BrokenRedis(fakeredis.aioredis.FakeRedis):
        def pipeline(self, *a, **k):
            raise ConnectionError("down")

    for fail_open, expected in ((True, 200), (False, 503)):
        app = create_app(make_settings(rate_limit_fail_open=fail_open), redis=BrokenRedis(decode_responses=True))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
                assert (await c.post("/graphql", json={"query": "{ __typename }"})).status_code == expected


async def test_graphiql_and_docs_disabled_by_default(client):
    assert (await client.get("/graphql", headers={"accept": "text/html"})).status_code in (404, 415, 400)
