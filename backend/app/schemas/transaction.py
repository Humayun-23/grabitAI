"""Transaction-layer schemas: delegated policies, proposed actions, results."""

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from app.services.taxonomy import categories_match


class DelegatedPolicy(BaseModel):
    """What the buyer agent is allowed to spend, decided by a human/delegator.

    Persisted per session/user as DelegatedPolicyModel; `id` is that row's
    key so the controller can enforce the transaction cap under a row lock.

    Mandate integrity: the policy is an Ed25519-signed mandate (AP2
    Intent-Mandate analog). `public_key`/`signature` cover the scoped spend
    constraints; the private key never persists. Rendered as base64 strings
    in JSON mode.
    """

    id: str
    max_transaction_amount: float = Field(gt=0)
    allowed_categories: list[str] = []
    allowed_merchant_verified_only: bool = True
    max_transactions: int = Field(default=1, ge=1)
    expires_at: datetime
    public_key: str | None = None  # base64 Ed25519 public key (raw 32 bytes)
    signature: str | None = None  # base64 Ed25519 signature over canonical mandate bytes

    def category_allowed(self, category: str) -> bool:
        """Empty allowlist means unrestricted; comparison is canonical."""
        if not self.allowed_categories:
            return True
        return any(categories_match(category, allowed) for allowed in self.allowed_categories)


class ProposedAction(BaseModel):
    """What the AI buyer WANTS to do -- produced by optimizer/ai_buyer.

    Carries no authority: it cannot move money, only ask. `variant_id` and
    `product_id` are required by the controller's inventory reservation step
    even though authorization itself only needs amount/category/merchant.
    """

    variant_id: str
    product_id: str
    amount: float = Field(gt=0)
    category: str
    merchant_id: str
    merchant_verified: bool


class AuthorizationResult(BaseModel):
    """Outcome of the single place a money-moving decision is finalized."""

    authorized: bool
    reason: str
    failed_rule: Literal[
        "mandate_signature_invalid",
        "expired",
        "category_not_allowed",
        "merchant_not_verified",
        "amount_exceeds_limit",
        "transaction_limit_reached",
        "unknown_policy",
    ] | None = None

    @property
    def detail(self) -> dict[str, Any]:
        return {"authorized": self.authorized, "reason": self.reason, "failed_rule": self.failed_rule}


class TransactionResult(BaseModel):
    status: Literal["blocked", "out_of_stock", "failed", "reserved", "awaiting_payment"]
    authorization: AuthorizationResult
    message: str
    order_id: str | None = None  # our order id == Razorpay receipt
    razorpay_order_id: str | None = None  # handed to the Checkout widget
    razorpay_key_id: str | None = None  # widget needs the public key id
    amount: float | None = None

    @property
    def ok(self) -> bool:
        return self.status in {"reserved", "awaiting_payment"}

    @field_validator("message")
    @classmethod
    def _message_clean(cls, v: str) -> str:
        # Demo surface: never leak tracebacks or driver errors into messages.
        return v.strip() or "no additional detail"


class OrderUpdate(BaseModel):
    """What a verified Razorpay event tells us about an order."""

    razorpay_payment_id: str | None = None
    failure_reason: str = ""
