"""Commerce tool interface: the controlled capability set the AI buyer uses.

Every function hits Postgres through SQLAlchemy (no raw SQL) and returns
Pydantic schema objects from app.schemas.commerce. They are exposed two ways:
- importable plain Python functions (the AI buyer calls these directly),
- FastAPI routes in app.api.routes.commerce for external/HTTP consumers.

Money is stored as Numeric(12,2); public values are floats.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import session_factory
from app.models import FulfillmentOptionModel, MerchantModel, PolicyModel, ProductModel, VariantModel
from app.schemas.commerce import Availability, Fulfillment, FulfillmentOption, Merchant, Policy, Product
from app.services.taxonomy import category_match_set


class NotFound(LookupError):
    """Requested commerce entity does not exist."""


@asynccontextmanager
async def _session_or(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    if session is not None:
        yield session
    else:
        async with session_factory() as owned:
            yield owned


def _product(row: ProductModel) -> Product:
    return Product.model_validate(row, from_attributes=True)


def _money(value: Decimal | float | int) -> float:
    return float(value)


async def search_products(
    category: str, max_price: float | None = None, *, session: AsyncSession | None = None
) -> list[Product]:
    """List products in `category`, optionally capped at `max_price`.

    Category matching resolves through the canonical taxonomy (aliases +
    inflection), so "laptop", "Laptops" and a stored "laptops" row all hit —
    LLM-produced categories are not consistently pluralized. Results are
    sorted by ascending base_price. Downstream consumers (optimizer candidate
    ordering) rely on this contract -- do not change the ordering without
    updating them.
    """
    forms = category_match_set(category)
    if not forms:
        return []
    async with _session_or(session) as s:
        stmt = select(ProductModel).where(func.lower(ProductModel.category).in_(forms))
        if max_price is not None:
            stmt = stmt.where(ProductModel.base_price <= max_price)
        stmt = stmt.order_by(ProductModel.base_price)
        rows = (await s.scalars(stmt)).all()
        return [_product(row) for row in rows]


async def get_product(product_id: str, *, session: AsyncSession | None = None) -> Product:
    async with _session_or(session) as s:
        row = await s.get(ProductModel, product_id)
    if row is None:
        raise NotFound(f"product {product_id!r} not found")
    return _product(row)


async def check_inventory(variant_id: str, *, session: AsyncSession | None = None) -> Availability:
    async with _session_or(session) as s:
        variant = await s.get(VariantModel, variant_id)
    if variant is None:
        raise NotFound(f"variant {variant_id!r} not found")
    return Availability(
        variant_id=variant.id,
        in_stock=variant.stock_qty > 0,
        qty=variant.stock_qty,
        restock_eta=variant.restock_eta,
    )


async def get_first_variant(product_id: str, *, session: AsyncSession | None = None) -> VariantModel:
    """The product's default purchasable variant (stable id-ascending pick)."""
    async with _session_or(session) as s:
        row = (
            await s.scalars(
                select(VariantModel).where(VariantModel.product_id == product_id).order_by(VariantModel.id)
            )
        ).first()
    if row is None:
        raise NotFound(f"product {product_id!r} has no variants")
    return row


async def in_stock_product_ids(*, session: AsyncSession | None = None) -> set[str]:
    """Product ids with at least one variant on the shelf (hard-filter input)."""
    async with _session_or(session) as s:
        rows = await s.execute(
            select(VariantModel.product_id).where(VariantModel.stock_qty > 0).distinct()
        )
    return set(rows.scalars().all())


async def get_price(variant_id: str, *, session: AsyncSession | None = None) -> float:
    """Total price of a variant: product base price plus its own price_delta."""
    async with _session_or(session) as s:
        stmt = (
            select(ProductModel.base_price, VariantModel.price_delta)
            .join(ProductModel, ProductModel.id == VariantModel.product_id)
            .where(VariantModel.id == variant_id)
        )
        row = (await s.execute(stmt)).first()
    if row is None:
        raise NotFound(f"variant {variant_id!r} not found")
    return _money(row.base_price + row.price_delta)


async def get_merchants(*, session: AsyncSession | None = None) -> dict[str, Merchant]:
    """All merchants keyed by id — the optimizer's reliability-factor map."""
    async with _session_or(session) as s:
        rows = (await s.scalars(select(MerchantModel))).all()
    return {row.id: Merchant.model_validate(row, from_attributes=True) for row in rows}


async def get_policies_bulk(
    product_ids: list[str], *, session: AsyncSession | None = None
) -> dict[str, Policy]:
    """Return policies for many products at once, keyed by product id — the
    optimizer's return-policy-factor map. Missing ids are simply absent."""
    if not product_ids:
        return {}
    async with _session_or(session) as s:
        rows = (await s.scalars(select(PolicyModel).where(PolicyModel.product_id.in_(product_ids)))).all()
    return {row.product_id: Policy.model_validate(row, from_attributes=True) for row in rows}


async def get_policies(product_id: str, *, session: AsyncSession | None = None) -> Policy:
    async with _session_or(session) as s:
        row = await s.get(PolicyModel, product_id)
    if row is None:
        raise NotFound(f"policy for product {product_id!r} not found")
    return Policy.model_validate(row, from_attributes=True)


async def get_fulfillment_options(product_id: str, *, session: AsyncSession | None = None) -> list[Fulfillment]:
    async with _session_or(session) as s:
        rows = (
            await s.scalars(select(FulfillmentOptionModel).where(FulfillmentOptionModel.product_id == product_id))
        ).all()
    options = [
        FulfillmentOption(method=row.method, eta_days=row.eta_days, cost=_money(row.cost)) for row in rows
    ]
    return [Fulfillment(product_id=product_id, options=options)]


async def calculate_total(
    variant_id: str,
    fulfillment_option: str | FulfillmentOption,
    *,
    session: AsyncSession | None = None,
) -> dict[str, float]:
    """Subtotal + fulfillment cost. `fulfillment_option` is a method name
    looked up on the variant's product, or a ready FulfillmentOption."""
    subtotal = await get_price(variant_id, session=session)
    async with _session_or(session) as s:
        variant = await s.get(VariantModel, variant_id)
        assert variant is not None  # get_price already verified existence
        if isinstance(fulfillment_option, str):
            rows = (
                await s.scalars(
                    select(FulfillmentOptionModel).where(
                        FulfillmentOptionModel.product_id == variant.product_id,
                        FulfillmentOptionModel.method == fulfillment_option,
                    )
                )
            ).all()
            if not rows:
                raise NotFound(f"fulfillment option {fulfillment_option!r} not found for {variant.product_id!r}")
            option = FulfillmentOption(method=rows[0].method, eta_days=rows[0].eta_days, cost=_money(rows[0].cost))
        else:
            option = fulfillment_option
    fulfillment_cost = _money(option.cost)
    return {
        "subtotal": round(subtotal, 2),
        "fulfillment_cost": fulfillment_cost,
        "total": round(subtotal + fulfillment_cost, 2),
    }
