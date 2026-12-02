import fakeredis.aioredis
from cryptography.fernet import Fernet
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.models import Base

SECRET = "test-secret-test-secret-test-secret-1234"


def make_settings(**overrides) -> Settings:
    base = dict(
        _env_file=None,
        environment="test",
        database_url="sqlite+aiosqlite://",
        jwt_secret=SECRET,
        log_level="CRITICAL" if not __import__("os").getenv("DM_DEBUG") else "ERROR",
        rate_limit_per_minute=1000,
        encryption_keys=Fernet.generate_key().decode(),
        allow_private_db_hosts=True,
        vector_backend="memory",
        queue_backend="inline",
    )
    base.update(overrides)
    return Settings(**base)


@pytest.fixture
def settings() -> Settings:
    return make_settings()


@pytest_asyncio.fixture
async def app(settings):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    application = create_app(settings, redis=redis)
    async with application.router.lifespan_context(application):
        async with application.state.db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        yield application


@pytest_asyncio.fixture
async def client(app):
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


class GraphQL:
    def __init__(self, client: AsyncClient) -> None:
        self.client = client

    async def __call__(self, query: str, variables: dict | None = None, token: str | None = None, api_key: str | None = None):
        headers = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if api_key:
            headers["X-API-Key"] = api_key
        resp = await self.client.post("/graphql", json={"query": query, "variables": variables or {}}, headers=headers)
        return resp.json()


@pytest.fixture
def gql(client) -> GraphQL:
    return GraphQL(client)


REGISTER = """mutation($i: RegisterInput!){ register(input:$i){ accessToken tokenType expiresIn user{ id email } } }"""
LOGIN = """mutation($i: LoginInput!){ login(input:$i){ accessToken user{ id email } } }"""


async def register_user(gql: GraphQL, email: str = "alice@example.com", password: str = "correct-horse-battery") -> str:
    data = await gql(REGISTER, {"i": {"email": email, "password": password}})
    return data["data"]["register"]["accessToken"]


@pytest.fixture(scope="session")
def _fake_groq_server():
    from tests.fake_groq import FakeGroq

    server = FakeGroq().start()
    yield server
    server.stop()


@pytest.fixture
def fake_groq(_fake_groq_server):
    _fake_groq_server.reset()
    return _fake_groq_server


def groq_settings(fake, **overrides):
    """Settings pointing the real Groq client at the local fake server, with fast retries."""
    base = dict(
        groq_api_key="gsk_test_key_not_real",
        groq_api_base=fake.base_url,
        groq_model="fake-model",
        groq_backoff_base_seconds=0.01,
        groq_backoff_max_seconds=0.05,
        groq_timeout_seconds=5,
    )
    base.update(overrides)
    return make_settings(**base)
