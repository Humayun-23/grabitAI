"""Cross-merchant evaluation: the federated discovery proof.

Two verified merchants sell the SAME laptop model ("Laptop B") with opposite
terms — Apex Tech Store at ₹56,000 with 1-day delivery, 30-day full-refund
returns and 0.95 reliability; QuickDeals Electronics at ₹53,500 with 5-day
delivery, all-sales-final and 0.70 reliability. The rubric must separate them
on merchant factors, not just specs, and the audit payload must expose those
factors cleanly.
"""

from datetime import UTC, datetime, timedelta

import pytest

from app.schemas.commerce import Merchant, Policy, Product
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import commerce_tools, mandate_signing, policy_engine
from app.services.intent_extraction import Intent
from app.services.optimizer import feature_weights, score_candidates

APEX = Merchant(id="m-apex", name="Apex Tech Store", verified=True, reliability_score=0.95)
QUICKDEALS = Merchant(id="m-quickdeals", name="QuickDeals Electronics", verified=True, reliability_score=0.70)
MERCHANTS = {"m-apex": APEX, "m-quickdeals": QUICKDEALS}

APEX_POLICY = Policy(product_id="LP-B", return_window_days=30, refund_type="full", cancellation_allowed=True)
QD_POLICY = Policy(product_id="LP-B", return_window_days=0, refund_type="none", cancellation_allowed=False)


def _laptop(product_id: str, merchant_id: str, price: float) -> Product:
    return Product(
        id=product_id,
        merchant_id=merchant_id,
        name="Laptop B",
        category="laptops",
        base_price=price,
        extensions={
            "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 12.0, "gaming_benchmark_score": 2600}
        },
    )


def _intent(**weights: float) -> Intent:
    return Intent(raw_message="q", soft_preferences=weights)


# --- rubric behavior -------------------------------------------------------------


async def test_identical_specs_tie_and_merchant_factors_decide(db_session) -> None:
    """Same hardware -> spec features normalize to 0.0 for both; the winner is
    decided purely by the merchant comparison factors supplied by the caller."""
    apex = _laptop("LP-APX-01", "m-apex", 56000.0)
    qd = _laptop("LP-QD-01", "m-quickdeals", 53500.0)

    ranked = await score_candidates(
        [apex, qd],
        _intent(merchant_reliability=0.6, return_policy=0.4),
        merchants=MERCHANTS,
        policies={"LP-APX-01": APEX_POLICY, "LP-QD-01": QD_POLICY},
    )

    assert ranked[0].product.id == "LP-APX-01"  # 0.95 reliability + 75 policy score
    assert ranked[1].product.id == "LP-QD-01"
    assert ranked[0].score_breakdown["reliability"] > ranked[1].score_breakdown["reliability"]
    assert ranked[0].score_breakdown["return_policy"] > ranked[1].score_breakdown["return_policy"]


async def test_price_heavy_intent_prefers_the_cheaper_merchant(db_session) -> None:
    apex = _laptop("LP-APX-01", "m-apex", 56000.0)
    qd = _laptop("LP-QD-01", "m-quickdeals", 53500.0)

    ranked = await score_candidates(
        [apex, qd],
        _intent(price=0.8, battery_life=0.2),
        merchants=MERCHANTS,
        policies={"LP-APX-01": APEX_POLICY, "LP-QD-01": QD_POLICY},
    )

    assert ranked[0].product.id == "LP-QD-01"  # ₹53,500 beats ₹56,000
    assert ranked[0].score > ranked[1].score


async def test_return_policy_feature_weights_and_scores(db_session) -> None:
    apex = _laptop("LP-APX-01", "m-apex", 56000.0)
    qd = _laptop("LP-QD-01", "m-quickdeals", 53500.0)
    policies = {"LP-APX-01": APEX_POLICY, "LP-QD-01": QD_POLICY}

    assert feature_weights(_intent(return_policy=1.0)) == {"return_policy": 1.0}

    ranked = await score_candidates(
        [apex, qd], _intent(return_policy=1.0), merchants=MERCHANTS, policies=policies
    )

    # Apex 30d + full + cancellable = 75; QuickDeals 0d + none = 0 -> full span
    assert ranked[0].score_breakdown["return_policy"] == pytest.approx(1.0)
    assert ranked[1].score_breakdown["return_policy"] == pytest.approx(0.0)


async def test_without_policy_map_the_factor_never_manufactures_a_winner(db_session) -> None:
    """No policies supplied -> every return_policy raw is missing -> 0.0 for
    everyone; the feature cannot manufacture a winner, so the documented
    id-ascending tiebreak decides."""
    apex = _laptop("LP-APX-01", "m-apex", 56000.0)
    qd = _laptop("LP-QD-01", "m-quickdeals", 53500.0)

    ranked = await score_candidates([apex, qd], _intent(return_policy=1.0))

    assert [s.product.id for s in ranked] == ["LP-APX-01", "LP-QD-01"]  # tie -> id asc
    assert all(s.score == 0.0 for s in ranked)
    assert all(s.score_breakdown == {"return_policy": 0.0} for s in ranked)


# --- audit payload ---------------------------------------------------------------


async def test_optimizer_scored_audit_details_merchant_factors(db_session) -> None:
    from sqlalchemy import select

    from app.models.transaction import AuditEventModel

    apex = _laptop("LP-APX-01", "m-apex", 56000.0)
    qd = _laptop("LP-QD-01", "m-quickdeals", 53500.0)

    await score_candidates(
        [apex, qd],
        _intent(merchant_reliability=0.6, return_policy=0.4),
        merchants=MERCHANTS,
        policies={"LP-APX-01": APEX_POLICY, "LP-QD-01": QD_POLICY},
        session_id="s-xmerch",
    )

    ev = (
        await db_session.scalars(
            select(AuditEventModel)
            .where(AuditEventModel.session_id == "s-xmerch", AuditEventModel.step == "optimizer_scored")
        )
    ).first()
    assert ev is not None
    factors = ev.detail["merchant_factors"]
    assert factors["merchant_id"] == "m-apex"
    assert factors["reliability_raw"] == pytest.approx(0.95)
    assert factors["return_policy_raw"] == pytest.approx(75.0)  # 30d + full(30) + cancel(15)
    assert ev.detail["score_breakdown"]["reliability"] > 0
    assert ev.detail["score_breakdown"]["return_policy"] > 0


# --- seeded catalog: the two merchants really coexist ----------------------------


async def test_seed_exposes_both_merchants_selling_laptop_b(db_session) -> None:
    laptops = await commerce_tools.search_products("laptop", session=db_session)
    by_merchant = {p.merchant_id for p in laptops}
    assert {"m-techbazaar", "m-apex", "m-quickdeals"} <= by_merchant

    apex = [p for p in laptops if p.id == "LP-APX-01"]
    qd = [p for p in laptops if p.id == "LP-QD-01"]
    assert apex and qd
    assert apex[0].base_price == 56000.0 and qd[0].base_price == 53500.0

    apex_policy = await commerce_tools.get_policies("LP-APX-01", session=db_session)
    qd_policy = await commerce_tools.get_policies("LP-QD-01", session=db_session)
    assert (apex_policy.return_window_days, apex_policy.refund_type) == (30, "full")
    assert (qd_policy.return_window_days, qd_policy.refund_type) == (0, "none")


async def test_policy_gate_accepts_both_verified_merchants(db_session) -> None:
    """A delegation that trusts verified sellers gates purchases from EITHER
    merchant — the federation, not a hardcoded single seller."""
    policy = mandate_signing.self_signed(
        DelegatedPolicy(
            id="delegation-federation",
            max_transaction_amount=60000.0,
            allowed_categories=["laptop"],
            allowed_merchant_verified_only=True,
            max_transactions=3,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )
    for merchant_id, price in (("m-apex", 56000.0), ("m-quickdeals", 53500.0)):
        action = ProposedAction(
            variant_id="v",
            product_id="p",
            amount=price,
            category="laptops",
            merchant_id=merchant_id,
            merchant_verified=True,
        )
        result = policy_engine.authorize(action, policy)
        assert result.authorized is True, merchant_id
