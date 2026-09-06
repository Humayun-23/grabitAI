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
from app.services import audit_trail, razorpay_client

LLM_PAYLOAD = {
    "category": "laptops",
    "hard_constraints": {"max_price": 6000},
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


# --- shared network-seam stubs (demo chain) -------------------------------------
# Razorpay order creation / payment status / LLM client / test keys. Tests use
# these as fixtures; every signature check still runs for real.

WEBHOOK_SECRET = "test-webhook-secret"
KEY_SECRET = "test-key-secret"


@pytest.fixture
def payment_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "razorpay_key_id", "rzp_test_keyid")
    monkeypatch.setattr(settings, "razorpay_key_secret", KEY_SECRET)
    monkeypatch.setattr(settings, "razorpay_webhook_secret", WEBHOOK_SECRET)


@pytest.fixture
def fake_create_order(monkeypatch: pytest.MonkeyPatch):
    """Razorpay Orders API stand-in that ALSO emits the real decision-point
    audit event, so the demo trace shows the razorpay step without network."""
    calls: list[dict] = []

    async def _fake(amount, currency="INR", receipt_id="", session_id="default", db=None, **kwargs):
        fake = {"id": f"order_fake_{receipt_id[-12:]}", "status": "created", "amount": int(amount * 100)}
        calls.append(fake)
        await audit_trail.log_event(
            session_id,
            "razorpay_order_created",
            {"razorpay_order_id": fake["id"], "amount_paise": fake["amount"], "receipt": receipt_id},
            message=f"Razorpay order {fake['id']} created for INR {amount:,.2f}.",
            db=db,
        )
        return fake

    monkeypatch.setattr(razorpay_client, "create_order", _fake)
    return calls


@pytest.fixture
def captured_payment(monkeypatch: pytest.MonkeyPatch):
    async def _captured(payment_id):
        return "captured"

    monkeypatch.setattr(razorpay_client, "get_payment_status", _captured)


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch):
    """Canned AsyncAnthropic stand-in so the REAL extract_intent runs.

    Also pins the seller/buyer negotiation to its deterministic path: the
    demo-script tests assert exact audit sequences, and live LLM picks would
    make them flaky. LLM negotiation paths are covered by dedicated unit
    tests with explicit stub clients.
    """

    class FakeMessages:
        async def create(self, **kwargs):
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=json.dumps(LLM_PAYLOAD))])

    monkeypatch.setattr(
        "app.services.intent_extraction._get_client",
        lambda: SimpleNamespace(messages=FakeMessages()),
    )
    monkeypatch.setattr("app.api.demo.resolve_llm_client", lambda: None)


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
