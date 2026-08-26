"""Payment surface round-trips: webhook events and checkout verification
against the REAL routes (httpx ASGI transport), plus the live-gated smoke of
the real Razorpay client.

Signature schemes exercised exactly as production verifies them:
- webhook: HMAC-SHA256(raw body, RAZORPAY_WEBHOOK_SECRET)
- checkout callback: HMAC-SHA256("{order_id}|{payment_id}", RAZORPAY_KEY_SECRET)
"""

import base64
import hashlib
import hmac
import json
import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import VariantModel
from app.models.transaction import AuditEventModel, DelegatedPolicyModel, OrderModel
from app.schemas.transaction import DelegatedPolicy, ProposedAction, TransactionResult
from app.services import mandate_signing, razorpay_client
from app.services.transaction_controller import execute

MERCHANT = "m-techbazaar"
VARIANT = "V-LP-TB-01-BASE"  # 12 seeded units
AMOUNT_RUPEES = 52990.0
AMOUNT_PAISE = 5299000
KEY_SECRET = "test-key-secret"
WEBHOOK_SECRET = "test-webhook-secret"


@pytest.fixture
def payment_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    """Point the cached Settings at deterministic test-mode secrets."""
    settings = get_settings()
    monkeypatch.setattr(settings, "razorpay_key_id", "rzp_test_keyid")
    monkeypatch.setattr(settings, "razorpay_key_secret", KEY_SECRET)
    monkeypatch.setattr(settings, "razorpay_webhook_secret", WEBHOOK_SECRET)


@pytest.fixture
def fake_create_order(monkeypatch: pytest.MonkeyPatch):
    """Stand in for the Razorpay Orders API so round-trips never touch network."""

    async def _fake(amount, currency="INR", receipt_id="", session_id="default"):
        return {"id": f"order_fake_{receipt_id[-12:]}", "status": "created", "amount": int(amount * 100)}

    monkeypatch.setattr(razorpay_client, "create_order", _fake)


def _sign(secret: str, message: str | bytes) -> str:
    data = message.encode() if isinstance(message, str) else message
    return hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()


def _webhook_body(event: str, entity: dict) -> bytes:
    return json.dumps({"event": event, "payload": {"payment": {"entity": entity}}}).encode()



async def _post_webhook(client: AsyncClient, body: bytes, signature: str):
    return await client.post("/api/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": signature})


async def test_get_payment_status_wraps_sdk_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """SDK failures inside the offloaded thread cross the seam as
    RazorpayError (cause preserved) so the checkout path can fail the order
    cleanly instead of surfacing a raw exception."""

    class _Boom:
        def fetch(self, payment_id):
            raise RuntimeError("razorpay sdk exploded")

    monkeypatch.setattr(razorpay_client, "_get_client", lambda: SimpleNamespace(payment=_Boom()))

    with pytest.raises(razorpay_client.RazorpayError) as excinfo:
        await razorpay_client.get_payment_status("pay_x")
    assert isinstance(excinfo.value.__cause__, RuntimeError)




async def test_razorpay_sdk_calls_run_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    """The blocking SDK calls execute on a worker thread, never the event
    loop thread -- the whole point of the to_thread offload."""
    import threading

    loop_thread = threading.get_ident()
    seen: dict[str, int] = {}

    class _Order:
        def create(self, payload):
            seen["create"] = threading.get_ident()
            return {"id": "order_t", "status": "created", "amount": payload["amount"]}

    class _Payment:
        def fetch(self, payment_id):
            seen["fetch"] = threading.get_ident()
            return {"status": "captured"}

    monkeypatch.setattr(razorpay_client, "_get_client", lambda: SimpleNamespace(order=_Order(), payment=_Payment()))

    order = await razorpay_client.create_order(100.0, receipt_id="offloop")
    status = await razorpay_client.get_payment_status("pay_offloop")

    assert order["id"] == "order_t" and status == "captured"
    assert seen["create"] != loop_thread
    assert seen["fetch"] != loop_thread


async def _post_checkout(client: AsyncClient, payload: dict):
    return await client.post("/api/checkout/verify", json=payload)


async def _awaiting_order(
    db_session: AsyncSession, fake_create_order: None, payment_secrets: None
) -> TransactionResult:
    """Run one gated purchase through to awaiting_payment and COMMIT it; the
    route handlers share this very session via the get_db override."""
    policy = mandate_signing.self_signed(
        DelegatedPolicy(
            id="delegation-pay-1",
            max_transaction_amount=60000.0,
            allowed_categories=["laptops"],
            allowed_merchant_verified_only=True,
            max_transactions=2,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    db_session.add(
        DelegatedPolicyModel(
            id=policy.id,
            max_transaction_amount=policy.max_transaction_amount,
            allowed_categories=policy.allowed_categories,
            allowed_merchant_verified_only=policy.allowed_merchant_verified_only,
            max_transactions=policy.max_transactions,
            transactions_used=0,
            expires_at=policy.expires_at,
            public_key=base64.b64decode(policy.public_key) if policy.public_key else None,
            signature=base64.b64decode(policy.signature) if policy.signature else None,
        )
    )
    action = ProposedAction(
        variant_id=VARIANT,
        product_id="LP-TB-01",
        amount=AMOUNT_RUPEES,
        category="laptops",
        merchant_id=MERCHANT,
        merchant_verified=True,
    )
    result = await execute(action, policy, session=db_session)
    await db_session.commit()
    assert result.status == "awaiting_payment" and result.razorpay_order_id
    return result


async def _refresh(db_session: AsyncSession, order_id: str) -> OrderModel:
    """Drop our snapshot so assertions observe what the ROUTE's session wrote."""
    await db_session.rollback()
    order = await db_session.get(OrderModel, order_id)
    assert order is not None
    return order


async def _stock(db_session: AsyncSession) -> int:
    variant = await db_session.get(VariantModel, VARIANT)
    assert variant is not None
    return variant.stock_qty


async def _used(db_session: AsyncSession, policy_id: str) -> int:
    delegation = await db_session.get(DelegatedPolicyModel, policy_id)
    assert delegation is not None
    return delegation.transactions_used


async def _audit_types(db_session: AsyncSession) -> list[str]:
    rows = await db_session.scalars(
        select(AuditEventModel.step).order_by(AuditEventModel.sequence_number, AuditEventModel.id)
    )
    return list(rows)

# --- webhook round-trips --------------------------------------------------------


async def test_webhook_captured_confirms_order(db_session, fake_create_order, payment_secrets, api_client) -> None:
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)
    body = _webhook_body(
        "payment.captured", {"id": "pay_test_1", "order_id": result.razorpay_order_id, "amount": AMOUNT_PAISE}
    )

    response = await _post_webhook(api_client, body, _sign(WEBHOOK_SECRET, body))

    assert response.status_code == 200
    data = response.json()
    assert data == {"status": "ok", "outcome": "confirmed", "order_id": result.order_id}
    order = await _refresh(db_session, result.order_id)
    assert order.status == "confirmed"
    assert order.razorpay_payment_id == "pay_test_1"
    assert await _stock(db_session) == 11  # committed sale: reservation stays spent
    assert await _used(db_session, "delegation-pay-1") == 1
    assert "order_confirmed" in await _audit_types(db_session)


async def test_webhook_captured_replay_is_idempotent(
    db_session, fake_create_order, payment_secrets, api_client
) -> None:
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)
    body = _webhook_body(
        "payment.captured", {"id": "pay_test_1", "order_id": result.razorpay_order_id, "amount": AMOUNT_PAISE}
    )
    signature = _sign(WEBHOOK_SECRET, body)

    first = await _post_webhook(api_client, body, signature)
    replay = await _post_webhook(api_client, body, signature)

    assert first.json()["outcome"] == "confirmed"
    assert replay.json()["outcome"] == "already_confirmed"
    assert await _stock(db_session) == 11  # never double-counts


async def test_webhook_failed_releases_reservation_and_refunds_delegation(
    db_session, fake_create_order, payment_secrets, api_client
) -> None:
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)
    body = _webhook_body(
        "payment.failed",
        {
            "id": "pay_fail_1",
            "order_id": result.razorpay_order_id,
            "amount": AMOUNT_PAISE,
            "error_description": "card declined by issuing bank",
        },
    )

    response = await _post_webhook(api_client, body, _sign(WEBHOOK_SECRET, body))

    assert response.status_code == 200
    assert response.json()["outcome"] == "failed"
    order = await _refresh(db_session, result.order_id)
    assert order.status == "failed"
    assert "card declined by issuing bank" in (order.failure_reason or "")
    assert await _stock(db_session) == 12  # unit back on the shelf
    assert await _used(db_session, "delegation-pay-1") == 0  # cap refunded
    assert "payment_failed" in await _audit_types(db_session)


async def test_webhook_bad_signature_is_rejected(
    db_session, fake_create_order, payment_secrets, api_client
) -> None:
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)
    body = _webhook_body(
        "payment.captured", {"id": "pay_evil", "order_id": result.razorpay_order_id, "amount": AMOUNT_PAISE}
    )

    response = await _post_webhook(api_client, body, _sign("attacker-guessed-secret", body))

    assert response.status_code == 200
    assert response.json() == {"status": "invalid_signature"}
    order = await _refresh(db_session, result.order_id)
    assert order.status == "awaiting_payment"  # untouched by the forged event
    assert await _stock(db_session) == 11
    assert "webhook_rejected" in await _audit_types(db_session)


async def test_webhook_without_configured_secret_fails_closed(monkeypatch, fake_create_order, api_client) -> None:
    """No RAZORPAY_WEBHOOK_SECRET configured -> every webhook is rejected,
    even one 'signed' with the empty secret."""
    settings = get_settings()
    monkeypatch.setattr(settings, "razorpay_webhook_secret", "")
    body = _webhook_body("payment.captured", {"id": "pay_x", "order_id": "order_x", "amount": 1})

    response = await _post_webhook(api_client, body, _sign("", body))

    assert response.json() == {"status": "invalid_signature"}


async def test_webhook_amount_mismatch_fails_and_releases(
    db_session, fake_create_order, payment_secrets, api_client
) -> None:
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)
    tampered = _webhook_body(
        "payment.captured", {"id": "pay_tamper", "order_id": result.razorpay_order_id, "amount": AMOUNT_PAISE - 1}
    )

    response = await _post_webhook(api_client, tampered, _sign(WEBHOOK_SECRET, tampered))

    assert response.json()["status"] == "amount_mismatch"
    order = await _refresh(db_session, result.order_id)
    assert order.status == "failed"
    assert await _stock(db_session) == 12
    assert await _used(db_session, "delegation-pay-1") == 0


async def test_failed_event_after_capture_never_releases_captured_money(
    db_session, fake_create_order, payment_secrets, api_client
) -> None:
    """Demo-critical: once money is captured, a later failure notification must
    NOT put the unit back on the shelf."""
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)
    captured = _webhook_body(
        "payment.captured", {"id": "pay_ok", "order_id": result.razorpay_order_id, "amount": AMOUNT_PAISE}
    )
    late_failure = _webhook_body(
        "payment.failed", {"id": "pay_ok", "order_id": result.razorpay_order_id, "amount": AMOUNT_PAISE}
    )

    await _post_webhook(api_client, captured, _sign(WEBHOOK_SECRET, captured))
    response = await _post_webhook(api_client, late_failure, _sign(WEBHOOK_SECRET, late_failure))

    assert response.json()["outcome"] == "refused_confirmed"
    order = await _refresh(db_session, result.order_id)
    assert order.status == "confirmed"
    assert await _stock(db_session) == 11


# --- checkout widget callback ---------------------------------------------------


async def test_checkout_verify_valid_signature_confirms(
    db_session, fake_create_order, payment_secrets, monkeypatch, api_client
):
    async def _captured(payment_id):
        return "captured"

    monkeypatch.setattr(razorpay_client, "get_payment_status", _captured)
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)

    response = await _post_checkout(
        api_client,
        {
            "razorpay_order_id": result.razorpay_order_id,
            "razorpay_payment_id": "pay_widget_1",
            "signature": _sign(KEY_SECRET, f"{result.razorpay_order_id}|pay_widget_1"),
        }
    )

    assert response.status_code == 200
    assert response.json()["status"] == "confirmed"
    order = await _refresh(db_session, result.order_id)
    assert order.status == "confirmed"
    assert order.razorpay_payment_id == "pay_widget_1"


async def test_checkout_verify_bad_signature_fails_and_releases(
    db_session, fake_create_order, payment_secrets, api_client
) -> None:
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)

    response = await _post_checkout(
        api_client,
        {
            "razorpay_order_id": result.razorpay_order_id,
            "razorpay_payment_id": "pay_evil",
            "signature": "deadbeef",
        }
    )

    assert response.json()["status"] == "invalid_signature"
    order = await _refresh(db_session, result.order_id)
    assert order.status == "failed"  # untrusted callback releases the unit
    assert await _stock(db_session) == 12


async def test_checkout_verify_uncaptured_payment_fails_and_releases(
    db_session, fake_create_order, payment_secrets, monkeypatch, api_client
) -> None:
    async def _authorized(payment_id):
        return "authorized"

    monkeypatch.setattr(razorpay_client, "get_payment_status", _authorized)
    result = await _awaiting_order(db_session, fake_create_order, payment_secrets)

    response = await _post_checkout(
        api_client,
        {
            "razorpay_order_id": result.razorpay_order_id,
            "razorpay_payment_id": "pay_authed",
            "signature": _sign(KEY_SECRET, f"{result.razorpay_order_id}|pay_authed"),
        }
    )

    assert response.json()["status"] == "payment_not_captured"
    order = await _refresh(db_session, result.order_id)
    assert order.status == "failed"
    assert await _stock(db_session) == 12


# --- live-gated: real Razorpay test-mode API -------------------------------------

_have_live_keys = bool(os.environ.get("RAZORPAY_KEY_ID")) and bool(os.environ.get("RAZORPAY_KEY_SECRET"))


@pytest.mark.skipif(
    not _have_live_keys,
    reason="export RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET (test-mode keys) to exercise the real API",
)
async def test_real_create_order_against_razorpay_test_mode() -> None:
    order = await razorpay_client.create_order(100.0, receipt_id="prompt8-smoke")

    assert str(order["id"]).startswith("order_")
    assert order["amount"] == 10000  # rupees -> paise conversion at the seam
    assert order["currency"] == "INR"
