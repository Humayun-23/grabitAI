"""Optimizer tests: deterministic rubric scoring, Section 9 reproduction."""

import math

from sqlalchemy import select

from app.models.transaction import AuditEventModel
from app.schemas.commerce import ElectronicsExtension, Merchant, Product
from app.schemas.optimizer import ScoredCandidate
from app.services.intent_extraction import Intent
from app.services.optimizer import feature_weights, score_candidates


def _product(
    pid: str,
    *,
    category: str = "laptops",
    price: float,
    merchant: str = "m-x",
    battery: float | None = None,
    gaming: float | None = None,
) -> Product:
    extensions: dict = {}
    if battery is not None or gaming is not None:
        extensions["electronics"] = ElectronicsExtension(
            battery_hours=battery, gaming_benchmark_score=gaming
        )
    return Product(
        id=pid,
        merchant_id=merchant,
        name=f"N-{pid}",
        category=category,
        base_price=price,
        extensions=extensions,
    )


def _merchant(mid: str, reliability: float) -> Merchant:
    return Merchant(id=mid, name=f"M-{mid}", verified=True, reliability_score=reliability)


# --- Section 9 reproduction (PROJECT_CONTEXT.md): Laptop A vs Laptop B -------
# Doc weights: battery 0.4, price 0.3, reliability 0.3. Under OUR normalization
# (min-max across survivors), the doc's fractional values become binary for a
# two-candidate set and equal reliabilities cancel -- recomputed expectations:
#   battery  A=0.0 B=1.0 | price(inverted)  A=1.0 B=0.0 | reliability  both 0.0
#   => A = 0.30, B = 0.40 -> B still wins by (battery_w - price_w) = 0.1.


async def test_section_9_battery_priority_laptop_b_beats_laptop_a(db_session) -> None:
    laptop_a = _product("LP-A", price=52000, merchant="m-fast", battery=7.0)
    laptop_b = _product("LP-B", price=57000, merchant="m-solid", battery=11.0)
    merchants = {"m-fast": _merchant("m-fast", 0.6), "m-solid": _merchant("m-solid", 0.6)}
    intent = Intent(
        raw_message="battery matters more than gaming",
        soft_preferences={"battery_life": 0.4, "price": 0.3, "merchant_reliability": 0.3},
    )

    ranked = await score_candidates([laptop_a, laptop_b], intent, merchants=merchants)

    assert [s.product.id for s in ranked] == ["LP-B", "LP-A"]
    assert ranked[0].score == pytest_approx(0.4)
    assert ranked[1].score == pytest_approx(0.3)
    assert math.isclose(ranked[0].score - ranked[1].score, 0.1, abs_tol=1e-9)
    assert ranked[0].score_breakdown == {"battery": 0.4, "price": 0.0, "reliability": 0.0}
    assert ranked[1].score_breakdown == {"battery": 0.0, "price": 0.3, "reliability": 0.0}
    assert "battery" in ranked[0].explanation

    # the decision point emits an optimizer_scored event carrying the winner's
    # full score_breakdown -- the judge-facing trace depends on it
    events = (await db_session.scalars(select(AuditEventModel).where(AuditEventModel.step == "optimizer_scored"))).all()
    assert len(events) == 1
    ev = events[0]
    assert ev.status == "ok"
    assert ev.detail["top_product_id"] == "LP-B"
    assert ev.detail["score_breakdown"] == ranked[0].score_breakdown
    assert ev.detail["survivors"] == 2


def pytest_approx(value: float):
    from pytest import approx

    return approx(value, abs=1e-6)


# --- full breakdown for every candidate, exact hand-computed arithmetic ------


async def test_breakdown_exact_and_ranking_three_candidates(db_session) -> None:
    p1 = _product("P1", price=50000, merchant="m1", battery=18.0)
    p2 = _product("P2", price=40000, merchant="m2", battery=10.0)
    p3 = _product("P3", price=60000, merchant="m1", battery=14.0)
    merchants = {"m1": _merchant("m1", 0.9), "m2": _merchant("m2", 0.5)}
    intent = Intent(
        raw_message="x",
        soft_preferences={"battery_life": 0.5, "price": 0.25, "merchant_reliability": 0.25},
    )

    ranked = await score_candidates([p1, p2, p3], intent, merchants=merchants)

    # min-max: battery P1=1 P2=0 P3=.5 | inverted price P1=.5 P2=1 P3=0 | reliability P1=1 P2=0 P3=1
    # scores: P1=.875  P3=.50   P2=.25
    assert [s.product.id for s in ranked] == ["P1", "P3", "P2"]
    assert ranked[0].score == pytest_approx(0.875)
    assert ranked[0].score_breakdown == {"battery": 0.5, "price": 0.125, "reliability": 0.25}
    assert ranked[1].score == pytest_approx(0.5)
    assert ranked[1].score_breakdown == {"battery": 0.25, "price": 0.0, "reliability": 0.25}
    assert ranked[2].score == pytest_approx(0.25)
    # breakdown always sums to score, for every candidate (audit-trail contract)
    for scored in ranked:
        assert math.isclose(sum(scored.score_breakdown.values()), scored.score, abs_tol=1e-6)


async def test_scoring_is_deterministic_across_calls(db_session) -> None:
    products = [
        _product("D1", price=50000, merchant="m1", battery=18.0),
        _product("D2", price=40000, merchant="m2", battery=10.0),
    ]
    merchants = {"m1": _merchant("m1", 0.9), "m2": _merchant("m2", 0.5)}
    intent = Intent(raw_message="x", soft_preferences={"battery_life": 0.6, "price": 0.4})

    first = await score_candidates(products, intent, merchants=merchants)
    second = await score_candidates(list(reversed(products)), intent, merchants=merchants)

    assert [s.model_dump() for s in first] == [s.model_dump() for s in second]


# --- hard-constraint filtering happens BEFORE scoring -------------------------


async def test_filter_drops_budget_category_and_stock_violations(db_session) -> None:
    keep = _product("LP-KEEP", price=35499, battery=12.0)
    over_budget = _product("LP-RICH", price=70000, battery=20.0)
    wrong_category = _product("LP-PHONE", category="phones", price=20000, battery=9.0)
    out_of_stock = _product("LP-GHOST", price=45000, battery=11.0)
    intent = Intent(category="laptop", hard_constraints={"max_price": 60000}, raw_message="q")

    ranked = await score_candidates(
        [keep, over_budget, wrong_category, out_of_stock],
        intent,
        available_product_ids={"LP-KEEP"},
    )

    assert [s.product.id for s in ranked] == ["LP-KEEP"]
    # sole survivor: every feature has span 0, so nothing differentiates it
    assert ranked[0].score == 0.0
    assert ranked[0].explanation.startswith("Only candidate passing hard constraints.")


# --- degenerate weight scenarios ----------------------------------------------


async def test_unsupported_and_policy_only_weights_stay_stable(db_session) -> None:
    a = _product("A1", price=100, battery=5.0)
    b = _product("B2", price=300, battery=9.0)

    no_prefs = Intent(raw_message="q")
    policy_only = Intent(raw_message="q", soft_preferences={"return_policy": 1.0})

    # no scorable preference at all -> no weights, zero scores, stable order
    assert feature_weights(no_prefs) == {}
    ranked = await score_candidates([b, a], no_prefs)
    assert [s.product.id for s in ranked] == ["A1", "B2"]
    assert all(s.score == 0.0 and s.score_breakdown == {} for s in ranked)
    assert isinstance(ranked[0], ScoredCandidate)

    # return_policy is now a WIRED feature: weights exist, but without a
    # policies map every raw value is missing -> 0.0 contributions, stable
    # id-ascending order (never a manufactured winner)
    assert feature_weights(policy_only) == {"return_policy": 1.0}
    ranked = await score_candidates([b, a], policy_only)
    assert [s.product.id for s in ranked] == ["A1", "B2"]
    assert all(s.score == 0.0 and s.score_breakdown == {"return_policy": 0.0} for s in ranked)

async def test_gaming_preference_ranks_higher_benchmark_first(db_session) -> None:
    weak_gpu = _product("G1", price=50000, battery=18.0, gaming=1800)
    strong_gpu = _product("G2", price=52000, battery=4.0, gaming=5800)
    intent = Intent(raw_message="gamer", soft_preferences={"gaming_performance": 1.0})

    ranked = await score_candidates([weak_gpu, strong_gpu], intent)

    assert [s.product.id for s in ranked] == ["G2", "G1"]
    assert ranked[0].score_breakdown["gaming"] == pytest_approx(1.0)


# --- machine-checkable evaluation payload ---------------------------------------


async def test_scored_audit_carries_arithmetic_evaluation(db_session) -> None:
    """The judge-facing contract: optimizer_scored must carry derived_weights
    (summing to 1.0), per-candidate raw/normalized values with a human-readable
    weighted-sum calculation string, and the tiebreaker flag -- so anyone can
    re-derive the winner with a calculator, no model required."""
    a = _product("A1", price=100, battery=5.0)
    b = _product("B2", price=300, battery=15.0)
    intent = Intent(raw_message="q", soft_preferences={"battery_life": 0.6, "price": 0.4})

    ranked = await score_candidates([a, b], intent, session_id="eval-payload")
    ev = (
        await db_session.scalars(
            select(AuditEventModel).where(
                AuditEventModel.session_id == "eval-payload",
                AuditEventModel.step == "optimizer_scored",
            )
        )
    ).first()

    detail = ev.detail
    weights = detail["derived_weights"]
    assert math.isclose(sum(weights.values()), 1.0, abs_tol=1e-9)
    assert weights == {"battery": pytest_approx(0.6), "price": pytest_approx(0.4)}

    evaluated = detail["candidates_evaluated"]
    assert [c["product_id"] for c in evaluated] == ["B2", "A1"]  # ranked order
    winner = evaluated[0]
    assert winner["raw"] == {"battery": 15.0, "price": 300.0}  # true rupees, not negated
    assert winner["normalized"] == {"battery": 1.0, "price": 0.0}
    # the calculation string IS the score, term for term
    assert winner["calculation"] == f"battery (1.000 x 0.600) + price (0.000 x 0.400) = {winner['score']:.3f}"
    assert winner["score"] == pytest_approx(ranked[0].score)
    assert detail["tiebreaker_applied"] is False


async def test_evaluation_flags_tiebreak_on_equal_scores(db_session) -> None:
    """Identical candidates -> identical scores -> the id-ascending tiebreak
    decided the winner, and the payload says so explicitly."""
    a = _product("A1", price=100, battery=5.0)
    b = _product("B2", price=100, battery=5.0)
    intent = Intent(raw_message="q", soft_preferences={"price": 1.0})

    ranked = await score_candidates([a, b], intent, session_id="eval-tie")
    ev = (
        await db_session.scalars(
            select(AuditEventModel).where(
                AuditEventModel.session_id == "eval-tie",
                AuditEventModel.step == "optimizer_scored",
            )
        )
    ).first()

    assert ranked[0].product.id == "A1"  # documented tiebreak
    assert ranked[0].score == ranked[1].score
    assert ev.detail["tiebreaker_applied"] is True
    assert [c["product_id"] for c in ev.detail["candidates_evaluated"]] == ["A1", "B2"]
