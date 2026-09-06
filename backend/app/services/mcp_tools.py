"""MCP read-only tools: foreign-agent reads over the buyer's capability set.

Thin wrappers over `commerce_tools` (search, detail, stock, price-total,
policies) plus the deterministic upsell pass (seller `suggest_upsell` +
buyer `review_upsell` with `use_llm=False`). Every call takes `session_id`
and audit-logs exactly one event, so foreign-agent reads appear on the
judge timeline:

- raw reads log `mcp_*` steps (they would otherwise leave no trace);
- the upsell pass reuses its domain steps (`upsell_suggested` /
  `upsell_declined`, `buyer_verdict`) instead of double-logging.

Lookup misses are clean `NotFound` errors: the failed audit row is written
first, then the typed exception re-raised (the MCP transport surfaces it
as a tool error, never a 500 mystery).

Read-only by construction: this module never imports `razorpay_client`
(hard architectural rule), and nothing here can reserve stock or move
money — gated purchase stays in Phase 5b.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.schemas.commerce import Availability, Policy, Product
from app.schemas.upsell import BuyerVerdict, UpsellSuggestion
from app.services import audit_trail, commerce_tools
from app.services.commerce_tools import NotFound
from app.services.intent_extraction import Intent
from app.services.upsell import review_upsell, suggest_upsell

logger = logging.getLogger("grabitai.mcp_tools")

MCP_TOOL_STEPS = (
    "mcp_search",
    "mcp_product_detail",
    "mcp_stock",
    "mcp_price_total",
    "mcp_policies",
)

__all__ = [
    "MCP_TOOL_STEPS",
    "NotFound",
    "search_products",
    "get_product_detail",
    "check_stock",
    "quote_total",
    "get_policies",
    "suggest_upsell_for_product",
    "evaluate_upsell_offer",
]


async def search_products(
    category: str,
    max_price: float | None = None,
    *,
    session_id: str = "default",
    session: AsyncSession | None = None,
) -> list[Product]:
    """List products in `category`, optionally capped at `max_price`."""
    try:
        products = await commerce_tools.search_products(category, max_price, session=session)
    except Exception as exc:  # noqa: BLE001 — audited, then re-raised
        await audit_trail.log_event(
            session_id,
            "mcp_search",
            {"category": category, "max_price": max_price, "error": str(exc)},
            status="failed",
            message=f"MCP search for {category!r} failed: {exc}.",
        )
        raise
    await audit_trail.log_event(
        session_id,
        "mcp_search",
        {
            "category": category,
            "max_price": max_price,
            "result_count": len(products),
            "result_ids": [p.id for p in products],
        },
        message=f"MCP search for {category!r} returned {len(products)} product(s).",
    )
    return products


async def get_product_detail(
    product_id: str, *, session_id: str = "default", session: AsyncSession | None = None
) -> Product:
    """One product's catalog detail (price always from the DB row)."""
    try:
        product = await commerce_tools.get_product(product_id, session=session)
    except NotFound as exc:
        await audit_trail.log_event(
            session_id,
            "mcp_product_detail",
            {"product_id": product_id, "error": str(exc)},
            status="failed",
            message=f"MCP detail lookup for {product_id!r} missed.",
        )
        raise
    await audit_trail.log_event(
        session_id,
        "mcp_product_detail",
        {
            "product_id": product.id,
            "name": product.name,
            "merchant_id": product.merchant_id,
            "base_price": product.base_price,
        },
        message=f"MCP detail: {product.name} at INR {product.base_price:,.0f}.",
    )
    return product


async def check_stock(
    variant_id: str, *, session_id: str = "default", session: AsyncSession | None = None
) -> Availability:
    """Live availability for one purchasable variant."""
    try:
        availability = await commerce_tools.check_inventory(variant_id, session=session)
    except NotFound as exc:
        await audit_trail.log_event(
            session_id,
            "mcp_stock",
            {"variant_id": variant_id, "error": str(exc)},
            status="failed",
            message=f"MCP stock lookup for {variant_id!r} missed.",
        )
        raise
    await audit_trail.log_event(
        session_id,
        "mcp_stock",
        {"variant_id": variant_id, **availability.model_dump()},
        message=(
            f"MCP stock: {variant_id} has {availability.qty} on the shelf."
            if availability.in_stock
            else f"MCP stock: {variant_id} is out of stock."
        ),
    )
    return availability


async def quote_total(
    variant_id: str,
    fulfillment_option: str,
    *,
    session_id: str = "default",
    session: AsyncSession | None = None,
) -> dict[str, float]:
    """Subtotal + fulfillment cost for one variant and method name."""
    try:
        breakdown = await commerce_tools.calculate_total(
            variant_id, fulfillment_option, session=session
        )
    except NotFound as exc:
        await audit_trail.log_event(
            session_id,
            "mcp_price_total",
            {"variant_id": variant_id, "fulfillment_option": fulfillment_option, "error": str(exc)},
            status="failed",
            message=f"MCP quote for {variant_id!r} failed: {exc}.",
        )
        raise
    await audit_trail.log_event(
        session_id,
        "mcp_price_total",
        {"variant_id": variant_id, "fulfillment_option": fulfillment_option, **breakdown},
        message=f"MCP quote: {variant_id} via {fulfillment_option} totals INR {breakdown['total']:,.2f}.",
    )
    return breakdown


async def get_policies(
    product_id: str, *, session_id: str = "default", session: AsyncSession | None = None
) -> Policy:
    """Return / refund / cancellation terms for one product."""
    try:
        policy = await commerce_tools.get_policies(product_id, session=session)
    except NotFound as exc:
        await audit_trail.log_event(
            session_id,
            "mcp_policies",
            {"product_id": product_id, "error": str(exc)},
            status="failed",
            message=f"MCP policy lookup for {product_id!r} missed.",
        )
        raise
    await audit_trail.log_event(
        session_id,
        "mcp_policies",
        {"product_id": product_id, **policy.model_dump()},
        message=f"MCP policies for {product_id}: {policy.return_window_days}-day {policy.refund_type} refund.",
    )
    return policy


async def suggest_upsell_for_product(
    product_id: str, *, session_id: str = "default", session: AsyncSession | None = None
) -> UpsellSuggestion | None:
    """Deterministic seller pitch for `product_id`'s best in-stock complement.

    Delegates to `upsell.suggest_upsell` with `use_llm=False`: cheapest-first
    pick among complement-tagged in-stock candidates, template pitch, price
    from the DB row. The call already audit-logs `upsell_suggested` (or
    `upsell_declined`), so no extra wrapper event — one call, one row.
    """
    try:
        selected = await commerce_tools.get_product(product_id, session=session)
    except NotFound as exc:
        await audit_trail.log_event(
            session_id,
            "upsell_declined",
            {"selected_product_id": product_id, "reason": str(exc)},
            message=f"No upsell offered: {product_id!r} not found.",
        )
        raise
    return await suggest_upsell(
        selected, selected.merchant_id, session=session, session_id=session_id, use_llm=False
    )


async def evaluate_upsell_offer(
    accessory_product_id: str,
    primary_price: float,
    *,
    max_budget: float | None = None,
    session_id: str = "default",
    session: AsyncSession | None = None,
) -> BuyerVerdict:
    """Advisory buyer verdict on one accessory: worth it or not, and why.

    Pure arithmetic (`WORTH_PRICE_RATIO` of the primary, budget headroom when
    `max_budget` is given). Never authorizes money. Audit-logs `buyer_verdict`
    via `review_upsell` — one call, one row.
    """
    try:
        product = await commerce_tools.get_product(accessory_product_id, session=session)
    except NotFound as exc:
        await audit_trail.log_event(
            session_id,
            "buyer_verdict",
            {"product_id": accessory_product_id, "error": str(exc)},
            status="failed",
            message=f"MCP evaluation for {accessory_product_id!r} missed.",
        )
        raise
    intent: Intent | None = None
    if max_budget is not None:
        intent = Intent(
            category="",
            hard_constraints={"max_price": max_budget},
            soft_preferences={},
            raw_message="",
        )
    suggestion = UpsellSuggestion(
        product=product,
        reason=f"MCP evaluation candidate: {product.name} at INR {float(product.base_price):,.0f}.",
        price=float(product.base_price),
    )
    return await review_upsell(
        suggestion,
        primary_price=primary_price,
        intent=intent,
        session_id=session_id,
        db=session,
        use_llm=False,
    )
