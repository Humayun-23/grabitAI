"""Demo orchestration schemas: the one-request buildathon script."""


from pydantic import BaseModel, Field

from app.schemas.transaction import DelegatedPolicy, TransactionResult
from app.schemas.upsell import UpsellSuggestion
from app.services.intent_extraction import Intent
from app.services.optimizer import ScoredCandidate


class DemoRunRequest(BaseModel):
    """One full agentic purchase walkthrough.

    `confirm_purchase` is the user/policy confirmation gate: False stops after
    the recommendation+upsell offer; True proceeds into the gated transaction
    and order confirmation. `accept_upsell` runs the offered accessory through
    its own separate gated transaction.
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
    upsell_purchase: TransactionResult | None = None


class UpsellExecuteRequest(BaseModel):
    """Deferred upsell execution: the accessory leg starts after the primary
    is confirmed, so the accessory leg runs afterwards through its own gate
    pass.

    The client names the products; the server prices the accessory from the
    catalog and re-derives the suggestion, so a client cannot dictate an
    amount or smuggle an unoffered product past the gate.
    """

    session_id: str = Field(min_length=1)
    policy_id: str = Field(min_length=1)  # the run's persisted mandate row
    selected_product_id: str = Field(min_length=1)
    accessory_product_id: str = Field(min_length=1)


class UpsellExecuteResponse(BaseModel):
    purchase: TransactionResult | None = None


class MandateAuthority(BaseModel):
    """How this transaction was authorized."""

    mechanism: str  # e.g. "delegated-policy gate + HMAC-verified settlement"
    rules: dict  # the gate's active constraints at decision time
    verified: bool  # did the gate allow the action


class MandateSettlement(BaseModel):
    """The money leg: order references and authorization state."""

    rail: str = "internal"
    order_id: str | None = None  # internal orders-table id
    amount_inr: float | None = None
    state: str  # none | authorized | failed


class MandateView(BaseModel):
    """Judge-facing wire format: the delegated mandate and transaction
    envelope rendered in a protocol-agnostic vocabulary. A read-only
    projection of the audit trail -- it authorizes and moves nothing."""

    protocol_version: str = "grabitAI-draft"
    session_id: str
    mandate_id: str | None = None  # delegated policy id
    authority: MandateAuthority
    intent_hash: str | None = None  # sha256 over the canonical intent JSON
    intent: dict | None = None
    settlement: MandateSettlement
