"""The buildathon demo script, as integration tests.

Each test walks POST /api/demo/run through the REAL chain -- LLM-shaped intent
(canned client), live catalog queries, the optimizer, the upsell pass, the
policy gate, inventory reservation, the Razorpay order, and signature-gated
payment confirmation -- and asserts the exact audit-trail shape the live
judge-facing trace must show.

Network boundaries are stubbed at the two seams Razorpay owns (order creation
and payment status); every signature check runs for real.
"""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import VariantModel
from app.models.transaction import AuditEventModel, DelegatedPolicyModel, OrderModel
from app.scripts.seed import CATALOG

COLLEGE_QUERY = "Find me a laptop for college under ₹6,000. Battery life matters more than gaming."
LLM_PAYLOAD = {
    "category": "laptops",
    "hard_constraints": {"max_price": 6000},
    "soft_preferences": {"battery_life": 0.6, "price": 0.4},
}
WEBHOOK_SECRET = "test-webhook-secret"
KEY_SECRET = "test-key-secret"

PRIMARY_STEPS = [
    ("intent_extracted", "ok"),
    ("candidates_filtered", "ok"),
    ("optimizer_scored", "ok"),
    ("upsell_suggested", "ok"),
    ("buyer_verdict", "ok"),
    ("mandate_verified", "ok"),
    ("policy_check", "ok"),
    ("inventory_reserved", "ok"),
    ("razorpay_order_created", "ok"),
    ("payment_verified", "ok"),
    ("order_confirmed", "ok"),
]
UPSELL_STEPS = [
    ("mandate_verified", "ok"),
    ("policy_check", "ok"),
    ("inventory_reserved", "ok"),
    ("razorpay_order_created", "ok"),
    ("payment_verified", "ok"),
    ("order_confirmed", "ok"),
]


def _policy(**overrides) -> dict:
    base = {
        "id": "delegation-demo",
        "max_transaction_amount": 6000.0,
        "allowed_categories": ["laptops", "accessories"],
        "allowed_merchant_verified_only": True,
        "max_transactions": 3,
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }
    return base | overrides


def _seeded_stock(variant_id: str) -> int:
    for entry in CATALOG:
        for variant in entry["variants"]:
            if variant["id"] == variant_id:
                return variant["stock_qty"]
    raise AssertionError(f"{variant_id} not in seed catalog")



async def _audit_steps(db_session, session_id: str) -> list[tuple[str, str]]:
    rows = await db_session.scalars(
        select(AuditEventModel)
        .where(AuditEventModel.session_id == session_id)
        .order_by(AuditEventModel.sequence_number, AuditEventModel.id)
    )
    return [(e.step, e.status) for e in rows]


async def _orders(db_session, session_id: str) -> list[OrderModel]:
    rows = await db_session.scalars(
        select(OrderModel).where(OrderModel.session_id == session_id).order_by(OrderModel.id)
    )
    return list(rows)


async def _stock(db_session, variant_id: str) -> int:
    variant = await db_session.get(VariantModel, variant_id)
    assert variant is not None
    return variant.stock_qty


async def _winner_variant_id(db_session, recommendation: dict) -> str:
    product_id = recommendation["product"]["id"]
    variant_id = (
        await db_session.scalars(
            select(VariantModel.id).where(VariantModel.product_id == product_id).order_by(VariantModel.id)
        )
    ).first()
    assert variant_id is not None
    return variant_id


# --- 1. happy path: college laptop, confirmed order, paid in test mode ----------


async def test_demo_happy_path_confirms_paid_order(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets, captured_payment
) -> None:
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-happy",
            "policy": _policy(),
            "confirm_purchase": True,
            "accept_upsell": False,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["intent"]["category"] == "laptop"  # canonical singular via taxonomy
    assert data["upsell"] is not None  # seller proposes, buyer reviews, human decides
    assert data["buyer_verdict"] is not None
    assert data["buyer_verdict"]["worth_it"] is True
    assert data["upsell_purchase"] is None
    assert data["purchase"]["status"] == "confirmed"
    assert data["purchase"]["authorization"]["authorized"] is True
    assert data["payment"]["status"] == "confirmed"

    winner_variant = await _winner_variant_id(db_session, data["recommendation"])
    order = (await _orders(db_session, "demo-happy"))[0]
    assert order.status == "confirmed"
    assert order.product_id == data["recommendation"]["product"]["id"]
    assert order.razorpay_order_id == data["purchase"]["razorpay_order_id"]
    assert order.razorpay_payment_id
    assert await _stock(db_session, winner_variant) == _seeded_stock(winner_variant) - 1
    delegation = await db_session.get(DelegatedPolicyModel, "delegation-demo")
    assert delegation is not None and delegation.transactions_used == 1

    assert await _audit_steps(db_session, "demo-happy") == PRIMARY_STEPS

    # the real webhook stays idempotent on top of the confirmed order
    body = json.dumps(
        {
            "event": "payment.captured",
            "payload": {
                "payment": {
                    "entity": {
                        "id": order.razorpay_payment_id,
                        "order_id": order.razorpay_order_id,
                        "amount": int(float(order.amount) * 100),
                    }
                }
            },
        }
    ).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), body, hashlib.sha256).hexdigest()
    webhook = await api_client.post(
        "/api/webhooks/razorpay", content=body, headers={"X-Razorpay-Signature": signature}
    )
    assert webhook.json()["outcome"] == "already_confirmed"


# --- 4. machine mandate: the AP2/x402 projection of recorded decisions -----------


async def test_mandate_endpoint_projects_recorded_decisions(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets, captured_payment
) -> None:
    """GET /api/demo/mandate/{session} re-renders the session's recorded
    decisions in the AP2/x402 draft vocabulary: policy id as mandate, gate
    rules as authority, sha256 over the canonical intent, and the Razorpay
    settlement state. Read-only -- it must move nothing."""
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-mandate",
            "policy": _policy(),
            "confirm_purchase": True,
            "accept_upsell": False,
        },
    )
    assert response.status_code == 200
    run = response.json()
    assert run["purchase"]["status"] == "confirmed"

    mandate = (await api_client.get("/api/demo/mandate/demo-mandate")).json()
    assert mandate["protocol_version"] == "AP2/x402-draft"
    assert mandate["mandate_id"] == "delegation-demo"
    assert mandate["authority"]["verified"] is True
    assert mandate["authority"]["rules"]["merchant_verified_only"] is True
    assert mandate["authority"]["rules"]["max_transaction_amount_inr"] == 6000.0

    # intent_hash is sha256 over the canonical JSON of the recorded intent
    recorded = (
        await db_session.scalars(
            select(AuditEventModel.detail).where(
                AuditEventModel.session_id == "demo-mandate",
                AuditEventModel.step == "intent_extracted",
            )
        )
    ).first()
    expected = hashlib.sha256(
        json.dumps(recorded, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    assert mandate["intent_hash"] == expected
    assert mandate["intent"]["category"] == "laptop"

    assert mandate["settlement"]["rail"] == "razorpay"
    assert mandate["settlement"]["state"] == "authorized"  # confirmed order
    assert mandate["settlement"]["order_id"] == run["purchase"]["order_id"]
    assert mandate["settlement"]["razorpay_order_id"] == run["purchase"]["razorpay_order_id"]
    assert mandate["settlement"]["amount_inr"] == pytest.approx(run["recommendation"]["product"]["base_price"])

    # no such session -> clean 404, never a projection from thin air
    missing = await api_client.get("/api/demo/mandate/never-happened")
    assert missing.status_code == 404


# --- 2. policy-block path: cap below the laptop price ---------------------------


async def test_demo_policy_block_stops_before_money_moves(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets
) -> None:
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-blocked",
            "policy": _policy(max_transaction_amount=2000.0),
            "confirm_purchase": True,
            "accept_upsell": False,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["recommendation"] is not None  # recommendation still happens
    assert data["purchase"]["status"] == "blocked"
    assert data["purchase"]["authorization"]["failed_rule"] == "amount_exceeds_limit"
    assert data["payment"] is None
    assert data["upsell_purchase"] is None

    # no Razorpay order, no reservation, no order row, no cap consumed
    assert fake_create_order == []
    assert await _orders(db_session, "demo-blocked") == []
    winner_variant = await _winner_variant_id(db_session, data["recommendation"])
    assert await _stock(db_session, winner_variant) == _seeded_stock(winner_variant)
    delegation = await db_session.get(DelegatedPolicyModel, "delegation-demo")
    assert delegation is not None and delegation.transactions_used == 0

    steps = await _audit_steps(db_session, "demo-blocked")
    assert steps == PRIMARY_STEPS[:5] + [("policy_check", "blocked")]
    assert all(step != "razorpay_order_created" for step, _ in steps)
    assert all(step != "inventory_reserved" for step, _ in steps)


# --- 3. upsell path: offer shown, acceptance is its own gated transaction --------


async def test_demo_accepted_upsell_runs_own_authorized_transaction(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets, captured_payment
) -> None:
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-upsell",
            "policy": _policy(max_transactions=3),
            "confirm_purchase": True,
            "accept_upsell": True,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["upsell"]["product"]["id"] == "AC-TB-SLEEVE"
    assert data["buyer_verdict"] is not None and data["buyer_verdict"]["worth_it"] is True
    assert data["upsell"]["requires_policy_check"] is True
    assert data["purchase"]["status"] == "confirmed"
    assert data["upsell_purchase"] is not None
    assert data["upsell_purchase"]["status"] == "confirmed"
    assert data["upsell_purchase"]["authorization"]["authorized"] is True
    assert data["upsell_payment"]["status"] == "confirmed"

    orders = await _orders(db_session, "demo-upsell")
    assert [o.status for o in orders] == ["confirmed", "confirmed"]
    winner_id = data["recommendation"]["product"]["id"]
    assert {o.product_id for o in orders} == {winner_id, "AC-TB-SLEEVE"}
    winner_variant = await _winner_variant_id(db_session, data["recommendation"])
    assert await _stock(db_session, winner_variant) == _seeded_stock(winner_variant) - 1
    assert await _stock(db_session, "V-AC-TB-SLEEVE") == 39  # 40 seeded, one sold
    delegation = await db_session.get(DelegatedPolicyModel, "delegation-demo")
    assert delegation is not None and delegation.transactions_used == 2  # cap counts both

    steps = await _audit_steps(db_session, "demo-upsell")
    assert steps == PRIMARY_STEPS + UPSELL_STEPS
    # the offer precedes both acceptances; every single event is green


# --- 5. live checkout mode: the widget settles, the server only verifies --------


async def test_demo_checkout_mode_defers_to_widget_then_verifies(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets, captured_payment
) -> None:
    """payment_mode="checkout": stop at awaiting_payment and hand the UI the
    widget material. The real settlement flows through the SAME
    signature-gated callback the scripted path uses — no shortcut, just a
    later trigger."""
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-checkout",
            "policy": _policy(),
            "confirm_purchase": True,
            "payment_mode": "checkout",
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["purchase"]["status"] == "awaiting_payment"
    assert data["payment"] is None  # nothing settled server-side
    assert data["purchase"]["razorpay_key_id"] == "rzp_test_keyid"
    assert data["purchase"]["razorpay_order_id"]

    winner_variant = await _winner_variant_id(db_session, data["recommendation"])
    order = (await _orders(db_session, "demo-checkout"))[0]
    assert order.status == "awaiting_payment"
    assert await _stock(db_session, winner_variant) == _seeded_stock(winner_variant) - 1  # held
    steps = await _audit_steps(db_session, "demo-checkout")
    assert steps == PRIMARY_STEPS[:9]  # through razorpay_order_created

    # widget callback: HMAC over order|payment with the real key secret
    payment_id = "pay_widget_test_001"
    signature = hmac.new(
        KEY_SECRET.encode(), f"{order.razorpay_order_id}|{payment_id}".encode(), hashlib.sha256
    ).hexdigest()
    verified = await api_client.post(
        "/api/checkout/verify",
        json={
            "razorpay_order_id": order.razorpay_order_id,
            "razorpay_payment_id": payment_id,
            "signature": signature,
        },
    )
    assert verified.status_code == 200
    assert verified.json()["status"] == "confirmed"

    await db_session.refresh(order)
    assert order.status == "confirmed"
    assert order.razorpay_payment_id == payment_id
    assert await _audit_steps(db_session, "demo-checkout") == PRIMARY_STEPS


async def test_demo_checkout_mode_degrades_to_auto_without_key(
    db_session, api_client, fake_llm, fake_create_order, captured_payment, monkeypatch
) -> None:
    """No key id configured -> checkout mode degrades to the scripted leg so
    keyless local runs still settle end to end."""
    monkeypatch.setattr(get_settings(), "razorpay_key_id", "")
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-checkout-nokey",
            "policy": _policy(),
            "confirm_purchase": True,
            "payment_mode": "checkout",
        },
    )
    assert response.status_code == 200
    data = response.json()
    assert data["purchase"]["status"] == "confirmed"
    assert data["payment"]["status"] == "confirmed"


async def test_demo_checkout_abandon_releases_reservation(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets
) -> None:
    """Widget dismissed without paying -> reservation released, order failed,
    no limbo. The no-limbo guarantee holds on the live-checkout path too."""
    run = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-abandon",
            "policy": _policy(),
            "confirm_purchase": True,
            "payment_mode": "checkout",
        },
    )
    data = run.json()
    razorpay_order_id = data["purchase"]["razorpay_order_id"]
    winner_variant = await _winner_variant_id(db_session, data["recommendation"])

    abandoned = await api_client.post(
        "/api/checkout/abandon", json={"razorpay_order_id": razorpay_order_id}
    )
    assert abandoned.status_code == 200
    assert abandoned.json()["status"] == "failed"
    assert abandoned.json()["released"] is True

    order = (await _orders(db_session, "demo-abandon"))[0]
    assert order.status == "failed"
    assert "abandoned" in order.failure_reason
    assert await _stock(db_session, winner_variant) == _seeded_stock(winner_variant)  # restored
    steps = await _audit_steps(db_session, "demo-abandon")
    assert ("payment_failed", "failed") in steps

    # idempotent: abandoning again is a clean no-op, not a double release
    replay = await api_client.post(
        "/api/checkout/abandon", json={"razorpay_order_id": razorpay_order_id}
    )
    assert replay.json()["status"] == "already_failed"


async def test_upsell_endpoint_runs_deferred_gated_leg(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets
) -> None:
    """POST /api/demo/upsell: the accessory leg starts after the widget
    settles the primary. Server re-derives the suggestion and prices from the
    catalog; a client-chosen non-offered product is a 422, never a purchase."""
    run = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-upsell-deferred",
            "policy": _policy(max_transactions=3),
            "confirm_purchase": True,
            "payment_mode": "checkout",
        },
    )
    data = run.json()
    winner_id = data["recommendation"]["product"]["id"]
    accessory_id = data["upsell"]["product"]["id"]

    # a product the optimizer did not complement is refused before any gate
    smuggled = await api_client.post(
        "/api/demo/upsell",
        json={
            "session_id": "demo-upsell-deferred",
            "policy_id": "delegation-demo",
            "selected_product_id": winner_id,
            "accessory_product_id": "laptop-tb-air-14",
        },
    )
    assert smuggled.status_code == 422

    leg = await api_client.post(
        "/api/demo/upsell",
        json={
            "session_id": "demo-upsell-deferred",
            "policy_id": "delegation-demo",
            "selected_product_id": winner_id,
            "accessory_product_id": accessory_id,
        },
    )
    assert leg.status_code == 200
    leg_data = leg.json()
    assert leg_data["purchase"]["status"] == "awaiting_payment"
    assert leg_data["purchase"]["razorpay_key_id"] == "rzp_test_keyid"
    assert leg_data["purchase"]["amount"] == data["upsell"]["price"]  # catalog-priced

    orders = await _orders(db_session, "demo-upsell-deferred")
    assert [o.status for o in orders] == ["awaiting_payment", "awaiting_payment"]
    assert {o.product_id for o in orders} == {winner_id, accessory_id}
    delegation = await db_session.get(DelegatedPolicyModel, "delegation-demo")
    assert delegation.transactions_used == 2  # cap counts the deferred leg too
    assert await _stock(db_session, "V-AC-TB-SLEEVE") == 39


async def test_mcp_demo_endpoint_runs_stage_beat(
    db_session, api_client, fake_create_order, payment_secrets
) -> None:
    """POST /api/demo/mcp runs Scenario 5: Foreign MCP agent flow.
    Verifies dry run, gated purchase, and cryptographic hash chain."""
    from app.services import audit_trail

    res = await api_client.post(
        "/api/demo/mcp",
        json={"session_id": "demo-mcp-test"},
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] == "success"
    assert "product_name" in data
    assert data["dry_run"]["authorized"] is True
    assert data["purchase"]["status"] == "awaiting_payment"

    # Cryptographic hash chain must verify cleanly over the session
    chain_check = await audit_trail.verify_chain("demo-mcp-test")
    assert chain_check["ok"] is True
    assert chain_check["checked"] >= 5
