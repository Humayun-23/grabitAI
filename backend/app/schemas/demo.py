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
