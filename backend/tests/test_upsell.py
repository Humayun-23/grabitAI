"""Upsell negotiation tests: LLM seller proposal, LLM buyer review, human decision."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select, update

from app.models import VariantModel
from app.models.transaction import AuditEventModel
from app.schemas.commerce import Product
from app.schemas.transaction import DelegatedPolicy
from app.schemas.upsell import UpsellSuggestion
from app.services.commerce_tools import get_product
from app.services.intent_extraction import Intent
from app.services.upsell import evaluate_upsell, review_upsell, suggest_upsell


def _llm_client(payload: dict | None = None, *, text: str | None = None, error: Exception | None = None):
    """Anthropic-compatible stub: canned JSON payload, raw text, or raised error."""

    class FakeMessages:
        async def create(self, **kwargs):
            if error is not None:
                raise error
            body = text if text is not None else json.dumps(payload)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=body)])

    return SimpleNamespace(messages=FakeMessages())

MERCHANT = "m-techbazaar"


async def test_in_stock_accessory_is_suggested(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)

    suggestion = await suggest_upsell(laptop, MERCHANT, session=db_session)

    assert suggestion is not None
    # cheapest in-stock complement wins deterministically (sleeve @ 129)
    assert suggestion.product.id == "AC-TB-SLEEVE"
    assert suggestion.product.accessory_for_categories
    # seller pitch: proper reason, not a bare label — names the pair + price math
    assert f"Frequently bought with {laptop.name}" in suggestion.reason
    assert "AC-TB-SLEEVE" in suggestion.reason or "Sleeve" in suggestion.reason or "INR" in suggestion.reason
    assert suggestion.price == 129.0
    # the SAME bounded transaction check as the primary purchase -- always on,
    # there is no lighter-weight path for upsells.
    assert suggestion.requires_policy_check is True


def _intent() -> Intent:
    return Intent(
        category="laptop",
        hard_constraints={"max_price": 6000},
        soft_preferences={"battery_life": 0.6, "price": 0.4},
        raw_message="Find me a laptop for college under 6000.",
    )


def _policy(**overrides) -> DelegatedPolicy:
    base = {
        "id": "delegation-test",
        "max_transaction_amount": 6000.0,
        "allowed_categories": ["laptops", "accessories"],
        "allowed_merchant_verified_only": True,
        "max_transactions": 3,
        "expires_at": datetime.now(UTC) + timedelta(hours=1),
    }
    return DelegatedPolicy(**(base | overrides))


def _suggestion() -> UpsellSuggestion:
    product = Product(
        id="AC-TB-SLEEVE", merchant_id=MERCHANT, name="Sleeve",
        category="accessories", base_price=129.0,
    )
    return UpsellSuggestion(product=product, reason="pitch", price=129.0)


async def test_seller_llm_picks_among_candidates_and_writes_pitch(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)
    client = _llm_client({"product_id": "AC-TB-MOUSE", "reason": "LLM pitch: precise control for campus work."})

    suggestion = await suggest_upsell(
        laptop, MERCHANT, session=db_session, intent=_intent(), primary_price=5000.0,
        llm_client=client, use_llm=True,
    )

    assert suggestion is not None
    assert suggestion.product.id == "AC-TB-MOUSE"  # LLM chose, DB validated
    assert suggestion.reason == "LLM pitch: precise control for campus work."
    assert suggestion.price != 0  # price from the DB row, never the LLM
    assert suggestion.reason_source == "llm"


async def test_seller_llm_unknown_id_falls_back_to_cheapest(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)
    client = _llm_client({"product_id": "AC-HALLUCINATED", "reason": "Ghost accessory."})

    suggestion = await suggest_upsell(
        laptop, MERCHANT, session=db_session, intent=_intent(), primary_price=5000.0,
        llm_client=client, use_llm=True,
    )

    assert suggestion is not None
    assert suggestion.product.id == "AC-TB-SLEEVE"  # hallucinated id rejected
    assert suggestion.reason_source == "llm_fallback"
    assert f"Frequently bought with {laptop.name}" in suggestion.reason


async def test_seller_llm_error_falls_back_to_template(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)
    client = _llm_client(error=RuntimeError("provider down"))

    suggestion = await suggest_upsell(
        laptop, MERCHANT, session=db_session, intent=_intent(), primary_price=5000.0,
        llm_client=client, use_llm=True,
    )

    assert suggestion is not None
    assert suggestion.product.id == "AC-TB-SLEEVE"
    assert suggestion.reason_source == "llm_fallback"


async def test_buyer_llm_verdict_used_when_guards_pass() -> None:
    client = _llm_client({"worth_it": True, "rationale": "LLM: sleeve fits college carry."})

    verdict = await review_upsell(
        _suggestion(), primary_price=5000.0, intent=_intent(), policy=_policy(),
        session_id="buyer-llm-ok", llm_client=client, use_llm=True,
    )

    assert verdict.worth_it is True
    assert verdict.rationale == "LLM: sleeve fits college carry."
    assert verdict.source == "llm"


async def test_buyer_llm_worth_it_vetoed_by_budget_guard() -> None:
    client = _llm_client({"worth_it": True, "rationale": "LLM loves the sleeve."})

    verdict = await review_upsell(
        _suggestion(), primary_price=5950.0, intent=_intent(), policy=_policy(),
        session_id="buyer-llm-veto", llm_client=client, use_llm=True,
    )

    assert verdict.worth_it is False  # LLM said yes; budget guard vetoed
    assert verdict.within_budget is False
    assert verdict.source == "llm"
    assert "vetoed" in verdict.rationale


async def test_buyer_llm_malformed_output_falls_back() -> None:
    client = _llm_client(text="not json at all")

    verdict = await review_upsell(
        _suggestion(), primary_price=5000.0, intent=_intent(), policy=_policy(),
        session_id="buyer-llm-bad", llm_client=client, use_llm=True,
    )

    assert verdict.worth_it is True  # deterministic base decides
    assert verdict.source == "llm_fallback"


async def test_seller_reason_ties_pitch_to_intent_and_price(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)

    suggestion = await suggest_upsell(
        laptop, MERCHANT, session=db_session, intent=_intent(), primary_price=5000.0
    )

    assert suggestion is not None
    assert "college" in suggestion.reason.lower()
    assert "~3%" in suggestion.reason  # 129 / 5000 price math in the pitch


def test_buyer_says_worth_it_when_cheap_within_budget_and_cap() -> None:
    verdict = evaluate_upsell(
        _suggestion(), primary_price=5000.0, intent=_intent(), policy=_policy()
    )

    assert verdict.worth_it is True
    assert verdict.within_budget is True
    assert verdict.within_cap is True
    assert verdict.price_ratio == round(129.0 / 5000.0, 6)
    assert "Worth it" in verdict.rationale


def test_buyer_rejects_when_bundle_exceeds_budget() -> None:
    verdict = evaluate_upsell(
        _suggestion(), primary_price=5950.0, intent=_intent(), policy=_policy()
    )

    assert verdict.worth_it is False
    assert verdict.within_budget is False
    assert "exceeds budget" in verdict.rationale


def test_buyer_rejects_when_cap_or_category_blocks() -> None:
    over_cap = evaluate_upsell(
        _suggestion(), primary_price=5000.0, intent=_intent(),
        policy=_policy(max_transaction_amount=100.0),
    )
    assert over_cap.worth_it is False
    assert over_cap.within_cap is False

    wrong_lane = evaluate_upsell(
        _suggestion(), primary_price=5000.0, intent=_intent(),
        policy=_policy(allowed_categories=["laptops"]),
    )
    assert wrong_lane.worth_it is False
    assert wrong_lane.within_cap is False


async def test_buyer_review_logs_advisory_verdict(db_session) -> None:
    verdict = await review_upsell(
        _suggestion(), primary_price=5000.0, intent=_intent(), policy=_policy(),
        session_id="upsell-negotiation", db=db_session,
    )

    assert verdict.worth_it is True
    rows = (
        await db_session.scalars(
            select(AuditEventModel).where(
                AuditEventModel.session_id == "upsell-negotiation",
                AuditEventModel.step == "buyer_verdict",
            )
        )
    ).all()
    assert len(rows) == 1
    assert rows[0].status == "ok"  # advisory, never a block — the human decides


async def test_no_matching_accessory_returns_none(db_session) -> None:
    # a category nothing is tagged as an accessory for
    camera = Product(
        id="CAM-1", merchant_id=MERCHANT, name="Cam", category="cameras", base_price=1000
    )
    assert await suggest_upsell(camera, MERCHANT, session=db_session) is None


async def test_other_merchants_catalog_returns_none(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)
    assert await suggest_upsell(laptop, "m-someone-else", session=db_session) is None


async def test_out_of_stock_complements_are_not_offered(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)
    accessory_ids = ["AC-TB-SLEEVE", "AC-TB-MOUSE", "AC-TB-STAND"]
    # No commit: the update must stay visible only inside this session --
    # committing would zero the accessories in the shared dev database.
    await db_session.execute(
        update(VariantModel).where(VariantModel.product_id.in_(accessory_ids)).values(stock_qty=0)
    )

    assert await suggest_upsell(laptop, MERCHANT, session=db_session) is None

def test_suggestion_schema_defaults_to_policy_gated() -> None:
    """The standalone offer object carries no order state: it is a display-only
    proposal with an accept/decline decision left to the user."""
    product = Product(id="P1", merchant_id="m", name="N", category="accessories", base_price=10)
    suggestion = UpsellSuggestion(product=product, reason="Frequently bought with N", price=10.0)
    assert isinstance(suggestion, UpsellSuggestion)
    assert suggestion.requires_policy_check is True
