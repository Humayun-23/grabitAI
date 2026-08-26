"""Live-demo case 4: an agent altering its own spending limit after the fact.

Creates a valid Ed25519-signed delegated policy, then tampers with the
stored spend ceiling (bumps max_transaction_amount) WITHOUT re-signing, and
shows authorize() refusing with `mandate_signature_invalid`.

Run standalone (needs a reachable DB for the end-to-end leg):
    python -m app.scripts.tamper_demo

Or run the same scenario as a test: pytest tests/test_mandate_signing.py
"""
from datetime import UTC, datetime, timedelta

from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import mandate_signing, policy_engine


def build_mandate() -> DelegatedPolicy:
    """The delegator sets their spending limits once; the mandate is signed."""
    policy = DelegatedPolicy(
        id="delegation-demo-tamper",
        max_transaction_amount=2000.0,  # deliberately tiny: the demo ceiling
        allowed_categories=["laptops", "accessories"],
        allowed_merchant_verified_only=True,
        max_transactions=3,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    return mandate_signing.self_signed(policy)


def tamper(policy: DelegatedPolicy, new_ceiling: float = 60000.0) -> DelegatedPolicy:
    """The agent rewrites its own spend ceiling AFTER signing -- no new signature.

    In production this is the DB row being edited out-of-band; here we mutate
    the same object a persisted row would hydrate into.
    """
    return policy.model_copy(update={"max_transaction_amount": new_ceiling})


def main() -> None:
    action = ProposedAction(
        variant_id="V-LP-TB-01-BASE",
        product_id="LP-TB-01",
        amount=52990.0,
        category="laptops",
        merchant_id="m-techbazaar",
        merchant_verified=True,
    )

    signed = build_mandate()
    print("1. signed mandate (ceiling INR 2,000):")
    print("   signature verifies:", mandate_signing.verify_mandate(signed))
    print("   authorize:", policy_engine.authorize(action, signed).failed_rule or "AUTHORIZED")

    tampered = tamper(signed, new_ceiling=60000.0)
    print("2. tampered mandate (ceiling bumped to INR 60,000, NOT re-signed):")
    print("   signature verifies:", mandate_signing.verify_mandate(tampered))
    result = policy_engine.authorize(action, tampered)
    print("   authorize:", result.failed_rule)
    print("   reason:   ", result.reason)


if __name__ == "__main__":
    main()
