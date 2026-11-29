import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from app.core.config import get_settings
from app.db.models import Base
from app.db.session import get_db
from app.main import app

AuthFactory = Callable[[str], Awaitable[dict[str, str]]]


@pytest_asyncio.fixture
async def session_factory(tmp_path, monkeypatch) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)

    async def override_get_db() -> AsyncIterator[AsyncSession]:
        async with factory() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(get_settings(), "storage_dir", str(tmp_path / "storage"))
    yield factory
    app.dependency_overrides.clear()
    await engine.dispose()


@pytest_asyncio.fixture
async def client(session_factory) -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest_asyncio.fixture
async def make_user(client: AsyncClient) -> AuthFactory:
    """Register + log in a user; returns auth headers."""

    async def _make(email: str | None = None) -> dict[str, str]:
        email = email or f"{uuid.uuid4().hex[:8]}@example.com"
        r = await client.post(
            "/api/v1/auth/register", json={"email": email, "password": "correct-horse-1"}
        )
        assert r.status_code == 201, r.text
        r = await client.post(
            "/api/v1/auth/login", json={"email": email, "password": "correct-horse-1"}
        )
        assert r.status_code == 200, r.text
        return {"Authorization": f"Bearer {r.json()['access_token']}"}

    return _make


async def create_workspace(client: AsyncClient, headers: dict[str, str], name: str = "WS") -> str:
    r = await client.post("/api/v1/workspaces", json={"name": name}, headers=headers)
    assert r.status_code == 201, r.text
    return r.json()["id"]
