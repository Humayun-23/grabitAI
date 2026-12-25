import json
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

import app.models  # noqa: F401  (registers ORM models on Base.metadata)
from app.core.config import get_settings
from app.core.db import Base, get_db
from app.main import app
from app.scripts.seed import seed
from app.services import audit_trail

LLM_PAYLOAD = {
    "category": "laptops",
    "hard_constraints": {"max_price": 60000},
    "soft_preferences": {"battery_life": 0.6, "price": 0.4},
}


@pytest.fixture
async def db_session():
    engine = create_async_engine(get_settings().database_url)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with factory() as session:
            await seed(session)
            yield session
    finally:
        await engine.dispose()
        # drop this loop's cached audit engine/redis client (per-loop runtime)
        await audit_trail.release_loop_resources()


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch):
    """Canned AsyncAnthropic stand-in so the REAL extract_intent runs."""

    class FakeMessages:
        async def create(self, **kwargs):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(LLM_PAYLOAD))])

    monkeypatch.setattr(
        "app.services.intent_extraction._get_client",
        lambda: SimpleNamespace(messages=FakeMessages()),
    )


@pytest.fixture
async def api_client(db_session):
    """HTTP client against the REAL routes with get_db overridden to serve THE
    test's session/engine: the app's module-level engine binds its asyncpg pool
    to whichever loop first used it, which detonates on the next test's loop."""

    async def _override_get_db():
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client
    app.dependency_overrides.clear()
