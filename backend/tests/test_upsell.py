"""Upsell pass tests: suggest, decline-to-suggest, and policy-check flag."""

from sqlalchemy import update

from app.models import VariantModel
from app.schemas.commerce import Product
from app.schemas.upsell import UpsellSuggestion
from app.services.commerce_tools import get_product
from app.services.upsell import suggest_upsell

MERCHANT = "m-techbazaar"


async def test_in_stock_accessory_is_suggested(db_session) -> None:
    laptop = await get_product("LP-TB-01", session=db_session)

    suggestion = await suggest_upsell(laptop, MERCHANT, session=db_session)

    assert suggestion is not None
    # cheapest in-stock complement wins deterministically (sleeve @ 1299)
    assert suggestion.product.id == "AC-TB-SLEEVE"
    assert suggestion.product.accessory_for_categories
    assert suggestion.reason == f"Frequently bought with {laptop.name}"
    assert suggestion.price == 1299.0
    # the SAME bounded transaction check as the primary purchase -- always on,
    # there is no lighter-weight path for upsells.
    assert suggestion.requires_policy_check is True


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
