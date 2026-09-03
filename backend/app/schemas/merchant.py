"""Merchant Growth Console schemas: revenue attribution for AI buyers."""

from datetime import datetime

from pydantic import BaseModel, Field


class RecentOrder(BaseModel):
    order_id: str
    product_name: str
    merchant_name: str
    session_id: str | None = None
    amount: float
    status: str
    created_at: datetime


class MerchantMetrics(BaseModel):
    """What the track's merchant half answers: is the AI buyer growing revenue?

    Every number is derived from the same orders/audit tables the gate writes —
    no parallel bookkeeping. `attach_rate` denominates by recorded
    `upsell_suggested` events, so it is an honest offer->settle conversion,
    not a vanity ratio.
    """

    ai_orders_confirmed: int
    ai_orders_failed: int
    ai_orders_refunded: int = 0
    ai_revenue_inr: float
    ai_refunded_inr: float = 0.0
    aov_inr: float | None = None
    upsell_offers: int
    upsell_accepted: int
    attach_rate: float | None = None  # accepted / offered, 0..1
    aov_with_accessory_inr: float | None = None
    aov_without_inr: float | None = None
    aov_uplift_pct: float | None = None
    recent: list[RecentOrder] = Field(default_factory=list)
