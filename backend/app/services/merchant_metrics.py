"""Merchant Growth Console metrics: AI-buyer revenue attribution.

Pure reads over the orders + audit_events tables — the same rows the gate
writes at decision time, so the console cannot disagree with the audit trail.
No LLM, no Razorpay calls, no side effects.
"""

from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.commerce import MerchantModel, ProductModel
from app.models.transaction import AuditEventModel, OrderModel
from app.schemas.merchant import MerchantMetrics, RecentOrder

ACCESSORY_CATEGORY = "accessories"


async def growth_metrics(session: AsyncSession, *, recent_limit: int = 20) -> MerchantMetrics:
    """Aggregate AI-attributed revenue, upsell attach rate, and AOV uplift.

    - AI-attributed: orders carrying a session_id (the AI buyer path stamps
      every gated order with one; manual/dashboard orders do not).
    - attach: a session is "attached" when a confirmed accessory order follows
      a confirmed primary (non-accessory) order in the same session.
    - AOV uplift: mean per-session total of attached sessions vs sessions with
      only a primary order — the Layer 2.5 revenue story in one number.
    """
    rows = (
        await session.execute(
            select(
                OrderModel,
                ProductModel.category,
                ProductModel.name,
                MerchantModel.name,
            )
            .join(ProductModel, OrderModel.product_id == ProductModel.id)
            .join(MerchantModel, ProductModel.merchant_id == MerchantModel.id)
            .where(OrderModel.session_id.is_not(None))
            .order_by(OrderModel.created_at.desc(), OrderModel.id.desc())
        )
    ).all()

    confirmed: list[tuple[OrderModel, str]] = []
    failed = 0
    refunded: list[OrderModel] = []
    for order, category, _product_name, _merchant_name in rows:
        if order.status == "confirmed":
            confirmed.append((order, category))
        elif order.status == "failed":
            failed += 1
        elif order.status == "refunded":
            refunded.append(order)

    revenue = sum(float(o.amount) for o, _ in confirmed)
    aov = round(revenue / len(confirmed), 2) if confirmed else None

    # session -> confirmed totals split by accessory vs primary
    session_primary: dict[str, float] = {}
    session_accessory: dict[str, float] = {}
    for order, category in confirmed:
        if category == ACCESSORY_CATEGORY:
            session_accessory[order.session_id] = session_accessory.get(order.session_id, 0.0) + float(order.amount)
        else:
            session_primary[order.session_id] = session_primary.get(order.session_id, 0.0) + float(order.amount)

    attached = sorted(set(session_accessory) & set(session_primary))
    primary_only = sorted(set(session_primary) - set(session_accessory))

    aov_with = (
        round(sum(session_accessory[s] + session_primary[s] for s in attached) / len(attached), 2)
        if attached
        else None
    )
    aov_without = (
        round(sum(session_primary[s] for s in primary_only) / len(primary_only), 2)
        if primary_only
        else None
    )
    uplift = (
        round((aov_with - aov_without) / aov_without * 100, 1)
        if aov_with is not None and aov_without not in (None, 0)
        else None
    )

    upsell_offers = (
        await session.execute(
            select(func.count())
            .select_from(AuditEventModel)
            .where(AuditEventModel.step == "upsell_suggested")
        )
    ).scalar_one()

    accepted = len(
        [1 for o, category in confirmed if category == ACCESSORY_CATEGORY]
    )

    recent = [
        RecentOrder(
            order_id=order.id,
            product_name=product_name,
            merchant_name=merchant_name,
            session_id=order.session_id,
            amount=float(Decimal(str(order.amount))),
            status=order.status,
            created_at=order.created_at,
        )
        for order, _category, product_name, merchant_name in rows[:recent_limit]
    ]

    return MerchantMetrics(
        ai_orders_confirmed=len(confirmed),
        ai_orders_failed=failed,
        ai_orders_refunded=len(refunded),
        ai_revenue_inr=round(revenue, 2),
        ai_refunded_inr=round(sum(float(o.amount) for o in refunded), 2),
        aov_inr=aov,
        upsell_offers=int(upsell_offers),
        upsell_accepted=accepted,
        attach_rate=round(accepted / int(upsell_offers), 3) if upsell_offers else None,
        aov_with_accessory_inr=aov_with,
        aov_without_inr=aov_without,
        aov_uplift_pct=uplift,
        recent=recent,
    )
