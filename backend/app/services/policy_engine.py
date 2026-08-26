"""Policy engine: the ONLY place a money-moving decision is finalized.

The AI buyer and optimizer produce `ProposedAction` objects -- requests, not
authority. `authorize()` evaluates a `DelegatedPolicy` against one action with
pure, deterministic arithmetic (no I/O, no LLM) and returns an
`AuthorizationResult` naming the specific rule that failed, if any.

Module-boundary enforcement of "the LLM can't move money":
- policy_engine imports NO payment module;
- transaction_controller imports policy_engine (and, from Prompt 8,
  razorpay_client);
- app/services/ai_buyer.py and app/services/optimizer.py must never import
  razorpay_client -- AGENTS.md hard architectural rule.
"""

from datetime import UTC, datetime

from app.schemas.transaction import AuthorizationResult, DelegatedPolicy, ProposedAction
from app.services import mandate_signing


def _expired(policy: DelegatedPolicy, now: datetime) -> bool:
    expires = policy.expires_at
    if expires.tzinfo is None:  # tolerate naive datetimes as UTC
        expires = expires.replace(tzinfo=UTC)
    return expires <= now


def authorize(
    action: ProposedAction,
    policy: DelegatedPolicy,
    *,
    transactions_used: int = 0,
    now: datetime | None = None,
) -> AuthorizationResult:
    """Evaluate every rule; first failure wins so reasons stay singular.

    Order: mandate signature integrity -> expiry -> category -> merchant
    verification -> amount cap -> transaction cap. `now` is injectable for
    deterministic tests.
    """
    current = now or datetime.now(UTC)

    # Mandate integrity FIRST: a policy whose signed constraints no longer
    # match its content is tampered evidence -- refuse before any other rule.
    if not mandate_signing.verify_mandate(policy):
        return AuthorizationResult(
            authorized=False,
            reason=(
                "Policy mandate failed integrity check — refusing to authorize. "
                f"Policy {policy.id!r} does not match its Ed25519 signature "
                "(tampered, unsigned, or malformed); no money moved."
            ),
            failed_rule="mandate_signature_invalid",
        )

    if _expired(policy, current):
        return AuthorizationResult(
            authorized=False,
            reason=f"Delegated policy {policy.id!r} expired at {policy.expires_at.isoformat()}; no money moved.",
            failed_rule="expired",
        )

    if not policy.category_allowed(action.category):
        allowed = ", ".join(policy.allowed_categories) or "(any)"
        return AuthorizationResult(
            authorized=False,
            reason=(
                f"Category {action.category!r} is not in the delegated allowlist "
                f"[{allowed}]; no money moved."
            ),
            failed_rule="category_not_allowed",
        )

    if policy.allowed_merchant_verified_only and not action.merchant_verified:
        return AuthorizationResult(
            authorized=False,
            reason=(
                f"Merchant {action.merchant_id!r} is not verified and this delegation "
                "allows verified merchants only; no money moved."
            ),
            failed_rule="merchant_not_verified",
        )

    if action.amount > policy.max_transaction_amount:
        return AuthorizationResult(
            authorized=False,
            reason=(
                f"Amount INR {action.amount:,.2f} exceeds the delegated per-transaction "
                f"cap of INR {policy.max_transaction_amount:,.2f}; no money moved."
            ),
            failed_rule="amount_exceeds_limit",
        )

    if transactions_used >= policy.max_transactions:
        return AuthorizationResult(
            authorized=False,
            reason=(
                f"Transaction limit reached ({transactions_used}/{policy.max_transactions} "
                "used on this delegation); no money moved."
            ),
            failed_rule="transaction_limit_reached",
        )

    return AuthorizationResult(authorized=True, reason="Within delegated policy limits.")
