"""Growth Console metrics: revenue attribution derived from gated orders.

Runs the real demo chain twice (primary-only and upsell-attached sessions)
and asserts the console's numbers against the same orders the gate wrote —
including the honest attach-rate denominator (recorded offers, not views).
"""

import pytest

from tests.test_demo import COLLEGE_QUERY, _policy


async def _run(api_client, session_id: str, *, accept_upsell: bool):
    return await api_client.post(
        "/api/demo/run",
        json={
            "message": COLLEGE_QUERY,
            "session_id": session_id,
            "policy": _policy(max_transactions=3),
            "confirm_purchase": True,
            "accept_upsell": accept_upsell,
        },
    )


async def test_metrics_project_gated_orders(
    db_session, api_client, fake_llm, fake_create_order, payment_secrets, captured_payment
) -> None:
    # session A: primary only. session B: primary + accepted accessory.
    assert (await _run(api_client, "metrics-a", accept_upsell=False)).status_code == 200
    assert (await _run(api_client, "metrics-b", accept_upsell=True)).status_code == 200

    response = await api_client.get("/api/merchant/metrics")
    assert response.status_code == 200
    m = response.json()

    assert m["ai_orders_confirmed"] == 3  # 2 primaries + 1 accessory
    assert m["ai_orders_failed"] == 0
    assert m["upsell_offers"] == 2  # one offer per run, recorded in the audit trail
    assert m["upsell_accepted"] == 1
    assert m["attach_rate"] == 0.5

    # AOV uplift: attached session basket (primary+accessory) vs primary-only
    assert m["aov_with_accessory_inr"] > m["aov_without_inr"] > 0
    expected_uplift = round(
        (m["aov_with_accessory_inr"] - m["aov_without_inr"]) / m["aov_without_inr"] * 100, 1
    )
    assert m["aov_uplift_pct"] == expected_uplift

    assert m["ai_revenue_inr"] == pytest.approx(
        m["aov_without_inr"] + m["aov_with_accessory_inr"], abs=0.01
    )
    assert len(m["recent"]) == 3
    statuses = {o["status"] for o in m["recent"]}
    assert statuses == {"confirmed"}
    assert all(o["session_id"] for o in m["recent"])  # AI-attributed only


async def test_metrics_on_empty_ledger(db_session, api_client) -> None:
    response = await api_client.get("/api/merchant/metrics")
    assert response.status_code == 200
    m = response.json()
    assert m["ai_orders_confirmed"] == 0
    assert m["ai_revenue_inr"] == 0
    assert m["attach_rate"] is None  # no offers recorded -> no vanity ratio
    assert m["aov_uplift_pct"] is None
    assert m["recent"] == []
