"""The demo script, as integration tests.

Each test walks POST /api/demo/run through the REAL chain -- LLM-shaped intent
(canned client), live catalog queries, the optimizer, the upsell pass, the
policy gate, inventory reservation, and order confirmation -- and asserts the
exact audit-trail shape the live judge-facing trace must show.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.models import VariantModel
from app.models.transaction import AuditEventModel, DelegatedPolicyModel, OrderModel
from app.scripts.seed import CATALOG

COLLEGE_QUERY = "Find me a laptop for college under ₹60,000. Battery life matters more than gaming."
LLM_PAYLOAD = {
    "category": "laptops",
    "hard_constraints": {"max_price": 60000},
    "soft_preferences": {"battery_life": 0.6, "price": 0.4},
}

PRIMARY_STEPS = [
    ("intent_extracted", "ok"),
    ("candidates_filtered", "ok"),
    ("optimizer_scored", "ok"),
    ("upsell_suggested", "ok"),
    ("mandate_verified", "ok"),
    ("policy_check", "ok"),
    ("inventory_reserved", "ok"),
    ("order_confirmed", "ok"),
]
UPSELL_STEPS = [
    ("mandate_verified", "ok"),
    ("policy_check", "ok"),
    ("inventory_reserved", "ok"),
    ("order_confirmed", "ok"),
]


def _policy(**overrides) -> dict:
    base = {
        "id": "delegation-demo",
        "max_transaction_amount": 60000.0,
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


# --- 1. happy path: college laptop, confirmed order -----------------------------


async def test_demo_happy_path_confirms_order(
    db_session, api_client, fake_llm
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
    assert data["recommendation"] is not None
    assert data["upsell"] is not None  # offered, but not accepted here
    assert data["upsell_purchase"] is None
    assert data["purchase"]["status"] == "confirmed"
    assert data["purchase"]["authorization"]["authorized"] is True

    winner_variant = await _winner_variant_id(db_session, data["recommendation"])
    order = (await _orders(db_session, "demo-happy"))[0]
    assert order.status == "confirmed"
    assert order.product_id == data["recommendation"]["product"]["id"]
    assert await _stock(db_session, winner_variant) == _seeded_stock(winner_variant) - 1
    delegation = await db_session.get(DelegatedPolicyModel, "delegation-demo")
    assert delegation is not None and delegation.transactions_used == 1

    assert await _audit_steps(db_session, "demo-happy") == PRIMARY_STEPS


# --- 2. machine mandate: the projection of recorded decisions -------------------


async def test_mandate_endpoint_projects_recorded_decisions(
    db_session, api_client, fake_llm
) -> None:
    """GET /api/demo/mandate/{session} re-renders the session's recorded
    decisions: policy id as mandate, gate rules as authority, sha256 over the
    canonical intent, and the settlement state. Read-only -- it must move
    nothing."""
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
    assert mandate["protocol_version"] == "grabitAI-draft"
    assert mandate["mandate_id"] == "delegation-demo"
    assert mandate["authority"]["verified"] is True
    assert mandate["authority"]["rules"]["merchant_verified_only"] is True
    assert mandate["authority"]["rules"]["max_transaction_amount_inr"] == 60000.0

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

    assert mandate["settlement"]["state"] == "authorized"  # confirmed order
    assert mandate["settlement"]["order_id"] == run["purchase"]["order_id"]
    assert mandate["settlement"]["amount_inr"] == pytest.approx(run["recommendation"]["product"]["base_price"])

    # no such session -> clean 404, never a projection from thin air
    missing = await api_client.get("/api/demo/mandate/never-happened")
    assert missing.status_code == 404


# --- 3. policy-block path: cap below the laptop price ---------------------------


async def test_demo_policy_block_stops_before_money_moves(
    db_session, api_client, fake_llm
) -> None:
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-blocked",
            "policy": _policy(max_transaction_amount=10000.0),
            "confirm_purchase": True,
            "accept_upsell": False,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["recommendation"] is not None  # recommendation still happens
    assert data["purchase"]["status"] == "blocked"
    assert data["purchase"]["authorization"]["failed_rule"] == "amount_exceeds_limit"
    assert data["upsell_purchase"] is None

    # no reservation, no order row, no cap consumed
    assert await _orders(db_session, "demo-blocked") == []
    winner_variant = await _winner_variant_id(db_session, data["recommendation"])
    assert await _stock(db_session, winner_variant) == _seeded_stock(winner_variant)
    delegation = await db_session.get(DelegatedPolicyModel, "delegation-demo")
    assert delegation is not None and delegation.transactions_used == 0

    steps = await _audit_steps(db_session, "demo-blocked")
    assert steps == PRIMARY_STEPS[:4] + [("policy_check", "blocked")]
    assert all(step != "inventory_reserved" for step, _ in steps)


# --- 4. upsell path: offer shown, acceptance is its own gated transaction -------


async def test_demo_accepted_upsell_runs_own_authorized_transaction(
    db_session, api_client, fake_llm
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
    assert data["upsell"]["requires_policy_check"] is True
    assert data["purchase"]["status"] == "confirmed"
    assert data["upsell_purchase"] is not None
    assert data["upsell_purchase"]["status"] == "confirmed"
    assert data["upsell_purchase"]["authorization"]["authorized"] is True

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


# --- 5. confirm_purchase=False stops after the offer ----------------------------


async def test_demo_no_confirmation_stops_after_offer(
    db_session, api_client, fake_llm
) -> None:
    response = await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": "demo-no-confirm",
            "policy": _policy(),
            "confirm_purchase": False,
            "accept_upsell": False,
        },
    )

    assert response.status_code == 200
    data = response.json()
    assert data["recommendation"] is not None
    assert data["purchase"] is None
    assert data["upsell_purchase"] is None

    # no order row created
    assert await _orders(db_session, "demo-no-confirm") == []
