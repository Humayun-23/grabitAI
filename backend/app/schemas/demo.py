"""Demo orchestration schemas: the one-request buildathon script."""

from pydantic import BaseModel, Field

from app.schemas.transaction import DelegatedPolicy, TransactionResult
from app.schemas.upsell import UpsellSuggestion
from app.services.intent_extraction import Intent
from app.services.optimizer import ScoredCandidate


class DemoRunRequest(BaseModel):
    """One full agentic purchase walkthrough.

    `confirm_purchase` is the user/policy confirmation gate: False stops after
    the recommendation+upsell offer; True proceeds into the gated transaction,
    the Razorpay payment leg, and confirmation. `accept_upsell` runs the
    offered accessory through its own separate gated transaction.
    """

    message: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    policy: DelegatedPolicy
    confirm_purchase: bool = False
    accept_upsell: bool = False


class DemoRunResponse(BaseModel):
    session_id: str
    intent: Intent
    considered: int  # products the category search returned
    recommendation: ScoredCandidate | None
    upsell: UpsellSuggestion | None
    purchase: TransactionResult | None = None
    payment: dict | None = None  # checkout-verification outcome for the primary
    upsell_purchase: TransactionResult | None = None
    upsell_payment: dict | None = None


class MandateAuthority(BaseModel):
    """How this transaction was authorized, in AP2/x402 vocabulary."""

    mechanism: str  # e.g. "delegated-policy gate + HMAC-verified settlement"
    rules: dict  # the gate's active constraints at decision time
    verified: bool  # did the gate allow the action


class MandateSettlement(BaseModel):
    """The money leg: Razorpay references and authorization state."""

    rail: str = "razorpay"
    razorpay_order_id: str | None = None
    order_id: str | None = None  # internal orders-table id
    amount_inr: float | None = None
    state: str  # none | created | authorized | failed


class MandateView(BaseModel):
    """Judge-facing wire format: the delegated mandate and transaction
    envelope rendered in the AP2/x402 draft vocabulary. A read-only
    projection of the audit trail -- it authorizes and moves nothing."""

    protocol_version: str = "AP2/x402-draft"
    session_id: str
    mandate_id: str | None = None  # delegated policy id
    authority: MandateAuthority
    intent_hash: str | None = None  # sha256 over the canonical intent JSON
    intent: dict | None = None
    settlement: MandateSettlement
