"""Layer 2.5 revenue-growth upsell pass: complement suggestions for a picked product.

After the optimizer selects the primary product, this pass asks one question:
does the merchant's catalog carry an accessory/complement that materially
serves the same intent? Products opt in via `Product.accessory_for_categories`
(e.g. a laptop sleeve carries ["laptops"]).

Contract (PROJECT_CONTEXT.md Section 2.5):
- The upsell is OFFERED, never auto-added: the return value is a standalone
  UpsellSuggestion the frontend displays with accept/decline actions; it joins
  the order only on explicit acceptance.
- The accepted upsell goes through the SAME bounded/gated transaction check as
  the primary purchase -- `requires_policy_check` is hard-coded True and there
  is deliberately no lighter-weight path.
- Deterministic choice: among in-stock complements, cheapest first, id as
  tiebreak. No complement in stock -> None.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import ProductModel, VariantModel
from app.schemas.commerce import Product
from app.schemas.upsell import UpsellSuggestion
from app.services import audit_trail
from app.services.taxonomy import normalize_category


@asynccontextmanager
async def _session_or(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """Reuse the caller's session or own one for the call's duration."""
    if session is not None:
        yield session
        return
    from app.core.db import session_factory

    async with session_factory() as owned:
        yield owned


async def suggest_upsell(
    selected: Product,
    merchant_id: str,
    *,
    session: AsyncSession | None = None,
    session_id: str = "default",
) -> UpsellSuggestion | None:
    """Find the merchant's best in-stock complement to `selected`.

    Returns a standalone offer object (never part of the order until the user
    accepts), or None when no tagged accessory is in stock. Cheapest in-stock
    match wins; id ascending breaks ties.
    """
    async with _session_or(session) as s:
        rows = (
            await s.scalars(
                select(ProductModel).where(
                    ProductModel.merchant_id == merchant_id,
                    ProductModel.id != selected.id,
                )
            )
        ).all()
        wanted = normalize_category(selected.category)
        complements = [
            p
            for p in rows
            if wanted and any(normalize_category(c) == wanted for c in (p.accessory_for_categories or []))
        ]
        if not complements:
            await _log_declined(session_id, selected, merchant_id, "no complement-tagged products")
            return None
        stock_rows = (
            await s.execute(
                select(VariantModel.product_id, VariantModel.stock_qty).where(
                    VariantModel.product_id.in_([p.id for p in complements])
                )
            )
        ).all()
        # Keep only products with at least one variant actually on the shelf.
        in_stock = {pid for pid, qty in stock_rows if qty > 0}
        complements = [p for p in complements if p.id in in_stock]
        if not complements:
            await _log_declined(session_id, selected, merchant_id, "complements out of stock")
            return None
        complements.sort(key=lambda p: (p.base_price, p.id))
        chosen = complements[0]

    suggestion = UpsellSuggestion(
        product=Product.model_validate(chosen, from_attributes=True),
        reason=f"Frequently bought with {selected.name}",
        price=float(chosen.base_price),
        requires_policy_check=True,
    )
    await audit_trail.log_event(
        session_id,
        "upsell_suggested",
        {
            "selected_product_id": selected.id,
            "product_id": chosen.id,
            "price": float(chosen.base_price),
            "reason": suggestion.reason,
        },
        message=f"Suggested {chosen.name} at INR {float(chosen.base_price):,.0f} alongside {selected.name}.",
    )
    return suggestion



async def _log_declined(session_id: str, selected: Product, merchant_id: str, reason: str) -> None:
    await audit_trail.log_event(
        session_id,
        "upsell_declined",
        {"selected_product_id": selected.id, "merchant_id": merchant_id, "reason": reason},
        message=f"No upsell offered for {selected.name}: {reason}.",
    )