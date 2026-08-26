"""Canonical taxonomy tests: normalization, aliases, and pipeline integration
across search filtering, policy authorization, and upsell discovery."""

from datetime import UTC, datetime, timedelta

import pytest

from app.schemas.commerce import Product
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import commerce_tools, mandate_signing, policy_engine
from app.services.intent_extraction import Intent, intent_from_llm_payload
from app.services.optimizer import filter_candidates
from app.services.taxonomy import (
    CANONICAL_ALIASES,
    categories_match,
    category_match_set,
    normalize_category,
    pluralize,
)
from app.services.upsell import suggest_upsell

MERCHANT = "m-techbazaar"


# --- normalize_category: plural, singular, irregular -----------------------------


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("laptop", "laptop"),
        ("laptops", "laptop"),
        ("  Laptops  ", "laptop"),
        ("accessorie", "accessory"),  # legacy malformed form self-heals
        ("batteries", "battery"),
        ("accessories", "accessory"),
        ("accessory", "accessory"),
        ("batteries", "battery"),
        ("battery", "battery"),
        ("electronics", "electronics"),
        ("electronic", "electronics"),
        ("mice", "mouse"),
        ("mouse", "mouse"),
        ("cameras", "camera"),
        ("monitors", "monitor"),
        ("monitor", "monitor"),
        ("", ""),
        ("   ", ""),
    ],
)
def test_normalize_category_canonical_forms(raw: str, canonical: str) -> None:
    assert normalize_category(raw) == canonical


@pytest.mark.parametrize(
    ("raw", "canonical"),
    [
        ("stories", "story"),  # -ies -> -y inflection
        ("classes", "class"),  # -sses -> -ss, never "clas"
        ("watches", "watch"),  # -ches -> -ch, never "wach"
        ("boxes", "box"),  # -xes -> -x
        ("glasses", "glasses"),  # -ss invariant, never "glasse"
        ("gaming", "gaming"),  # no trailing s: untouched
    ],
)
def test_normalize_category_unknown_terms_inflect_safely(raw: str, canonical: str) -> None:
    """Unaliased terms inflect by rule WITHOUT producing malformed tokens."""
    assert normalize_category(raw) == canonical
    assert normalize_category(raw) != "accessorie"  # the old naive slice


def test_every_alias_resolves_to_its_canonical() -> None:
    for alias, canonical in CANONICAL_ALIASES.items():
        assert normalize_category(alias) == canonical


def test_categories_match_and_match_set() -> None:
    assert categories_match("laptop", "laptops")
    assert categories_match("Accessories", "accessory")
    assert not categories_match("laptop", "accessory")
    assert not categories_match("", "laptop")  # empty is not a wildcard here

    assert category_match_set("laptop") == {"laptop", "laptops"}
    assert category_match_set("accessories") == {"accessory", "accessories", "accessorie"}
    assert category_match_set("electronics") == {"electronics", "electronic"}
    assert category_match_set("") == frozenset()
    assert pluralize("accessory") == "accessories" and pluralize("electronics") == "electronics"


def test_intent_payload_categories_are_canonicalized() -> None:
    intent = intent_from_llm_payload({"category": "  Laptops ", "hard_constraints": {}}, "q")
    assert intent.category == "laptop"
    assert intent_from_llm_payload({"category": "accessories", "hard_constraints": {}}, "q").category == "accessory"


# --- search filtering ------------------------------------------------------------


async def test_search_finds_catalog_under_all_spellings(db_session) -> None:
    laptops = await commerce_tools.search_products("laptops", session=db_session)
    assert len(laptops) == 13  # 10 TechBazaar + Apex + QuickDeals + TechBazaar Book B
    assert await commerce_tools.search_products("laptop", session=db_session) == laptops
    assert await commerce_tools.search_products("  LAPTOPS  ", session=db_session) == laptops

    accessories = await commerce_tools.search_products("accessories", session=db_session)
    assert len(accessories) == 3
    assert await commerce_tools.search_products("accessory", session=db_session) == accessories

    assert await commerce_tools.search_products("batteries", session=db_session) == []
    assert await commerce_tools.search_products("", session=db_session) == []


# --- policy authorization --------------------------------------------------------


def _policy(allowed: list[str]) -> DelegatedPolicy:
    return mandate_signing.self_signed(
        DelegatedPolicy(
            id="p1",
            max_transaction_amount=60000.0,
            allowed_categories=allowed,
            allowed_merchant_verified_only=True,
            max_transactions=3,
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
    )


def _action(category: str) -> ProposedAction:
    return ProposedAction(
        variant_id="v1",
        product_id="p1",
        amount=100.0,
        category=category,
        merchant_id=MERCHANT,
        merchant_verified=True,
    )


@pytest.mark.parametrize(
    ("allowed", "requested"),
    [
        (["laptops"], "laptop"),
        (["laptop"], "laptops"),
        (["Laptops"], "LAPTOP"),
        (["accessories"], "accessory"),
        (["accessory"], "accessories"),
        (["batteries"], "battery"),
    ],
)
def test_policy_allowlist_matches_across_spellings(allowed: list[str], requested: str) -> None:
    assert _policy(allowed).category_allowed(requested) is True


def test_policy_allowlist_still_rejects_other_categories() -> None:
    assert _policy(["laptops"]).category_allowed("accessory") is False
    assert _policy(["accessory"]).category_allowed("laptop") is False


def test_policy_empty_allowlist_is_unrestricted() -> None:
    """Documented contract: empty allowlist means any category."""
    policy = _policy([])
    assert policy.category_allowed("laptops") is True
    assert policy_engine.authorize(_action("laptops"), policy).authorized is True


def test_policy_engine_authorizes_singular_allowlist_against_plural_action() -> None:
    result = policy_engine.authorize(_action("laptops"), _policy(["laptop"]))
    assert result.authorized is True and result.failed_rule is None


# --- upsell discovery ------------------------------------------------------------


def _product(category: str) -> Product:
    return Product(id="LP-TB-01", merchant_id=MERCHANT, name="Aurora X14", category=category, base_price=52990.0)


async def test_upsell_finds_sleeve_from_singular_and_plural_category(db_session) -> None:
    for category in ("laptops", "laptop", "LAPTOPS"):
        suggestion = await suggest_upsell(_product(category), MERCHANT, session=db_session)
        assert suggestion is not None, category
        assert suggestion.product.id == "AC-TB-SLEEVE"
        assert suggestion.requires_policy_check is True


async def test_upsell_declines_when_tags_do_not_canonicalize(db_session) -> None:
    assert await suggest_upsell(_product("cameras"), MERCHANT, session=db_session) is None


# --- optimizer filtering ---------------------------------------------------------


def test_filter_candidates_matches_singular_intent_against_plural_catalog() -> None:
    laptops = _product("laptops")
    phones = _product("phones")
    intent = Intent(category="laptop", raw_message="q")

    survivors = filter_candidates([laptops, phones], intent)

    assert [p.id for p in survivors] == ["LP-TB-01"]
    assert filter_candidates([laptops], Intent(category="LAPTOPS", raw_message="q")) == [laptops]
    # empty intent category disables the filter entirely
    assert filter_candidates([laptops, phones], Intent(raw_message="q")) == [laptops, phones]
