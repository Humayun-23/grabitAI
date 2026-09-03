"""Delegated policies, orders, and audit trail persistence."""

from datetime import UTC, datetime

from sqlalchemy import JSON, Boolean, DateTime, Index, Integer, LargeBinary, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB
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
    # Ed25519 mandate integrity (AP2 Intent-Mandate analog): only PUBLIC
    # material persists; the signing key exists solely at creation time.
    public_key: Mapped[bytes | None] = mapped_column(LargeBinary(32), nullable=True)
    signature: Mapped[bytes | None] = mapped_column(LargeBinary(64), nullable=True)


class AuditEventModel(Base):
    """One append-only entry in the demo's decision timeline.

    Persisted here AND published to Redis channel `audit:{session_id}` at the
    moment of the decision; /ws/audit/{session_id} streams that channel to the
    judge-facing live trace.
    """

    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_session_seq", "session_id", "sequence_number"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), default=lambda: datetime.now(UTC)
    )
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    sequence_number: Mapped[int] = mapped_column(Integer, nullable=False)
    step: Mapped[str] = mapped_column(String(64))
    message: Mapped[str] = mapped_column(Text, default="")
    detail: Mapped[dict] = mapped_column(JSONB, default=dict)
    status: Mapped[str] = mapped_column(String(16), default="ok")
    # Tamper-evident hash chain: event_hash = SHA256(canonical event bytes +
    # prev_hash); genesis prev is "GENESIS:{session_id}". Nullable so legacy
    # rows stay readable; NULL means unchained (verify reports, never passes).
    prev_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)
    event_hash: Mapped[str | None] = mapped_column(String(64), nullable=True, default=None)


class AuditSessionCounterModel(Base):
    """Per-session monotonic audit sequence allocator.

    `last_sequence` is advanced by an atomic INSERT … ON CONFLICT DO UPDATE
    RETURNING upsert, so events logged from mixed transaction contexts
    (caller's transaction vs the audit runtime's own session) receive
    strictly increasing, gap-tolerant sequence numbers in log-call order.
    """

    __tablename__ = "audit_session_counters"

    session_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_sequence: Mapped[int] = mapped_column(Integer, nullable=False, default=0)


class OrderModel(Base):
    """One gated purchase attempt and its payment lifecycle.

    reserved -> awaiting_payment -> confirmed | failed.
    A confirmed order can later move to `refunded` (buyer cancel: Razorpay
    refund, stock + delegation cap restored). A failed order releases its
    reservation; stock only becomes a committed sale on `confirmed`, which
    requires a signature-verified Razorpay event.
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
    session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    failure_reason: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
