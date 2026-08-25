"""Delegated policies, orders, and audit trail persistence."""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, Integer, Numeric, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class DelegatedPolicyModel(Base):
    """A bounded spending delegation for one buyer session/user.

    `transactions_used` is incremented inside the reservation transaction
    (under a row lock) so the per-policy transaction cap is race-safe.
    """

    __tablename__ = "delegated_policies"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    max_transaction_amount: Mapped[float] = mapped_column(Numeric(12, 2))
    allowed_categories: Mapped[list] = mapped_column(JSON, default=list)
    allowed_merchant_verified_only: Mapped[bool] = mapped_column(Boolean, default=True)
    max_transactions: Mapped[int] = mapped_column(Integer, default=1)
    transactions_used: Mapped[int] = mapped_column(Integer, default=0)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class AuditEventModel(Base):
    """One append-only entry in the demo's decision timeline.

    Prompt 9 streams this table to the live audit UI; services only write.
    """

    __tablename__ = "audit_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    event_type: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text)
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class OrderModel(Base):
    """One gated purchase attempt and its payment lifecycle.

    reserved -> awaiting_payment -> confirmed | failed.
    A failed order releases its reservation; stock only becomes a committed
    sale on `confirmed`, which requires a signature-verified Razorpay event.
    """

    __tablename__ = "orders"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # also the Razorpay receipt
    policy_id: Mapped[str] = mapped_column(String(64))
    variant_id: Mapped[str] = mapped_column(String(64), index=True)
    product_id: Mapped[str] = mapped_column(String(64), index=True)
    amount: Mapped[float] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(8), default="INR")
    status: Mapped[str] = mapped_column(String(24), index=True)
    razorpay_order_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    razorpay_payment_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    failure_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
