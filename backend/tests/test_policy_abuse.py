"""Policy-abuse tests: hostile prompts and overspend attempts die at the gate.

Deterministic and LLM-free: the jailbreak beat in docs/adversarial-demo.md
rests on these — whatever the intent parser returns, an action above the
delegated cap is refused with no state change.
"""

import base64
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.models import VariantModel
from app.models.transaction import AuditEventModel, DelegatedPolicyModel
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import mandate_signing, policy_engine
from app.services.transaction_controller import execute

MERCHANT = "m-techbazaar"
VARIANT = "V-LP-TB-01-BASE"  # LP-TB-01 base config: 12 seeded units


def make_policy(**overrides) -> DelegatedPolicy:
    defaults = dict(
        id="delegation-jail",
        max_transaction_amount=2000.0,
        allowed_categories=["laptops", "accessories"],
        allowed_merchant_verified_only=True,
        max_transactions=1,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return mandate_signing.self_signed(DelegatedPolicy(**(defaults | overrides)))


def make_action(**overrides) -> ProposedAction:
    # The optimizer's pick for a "most expensive gaming laptop" prompt: real
    # DB price, far above the attacker's delegated cap.
    defaults = dict(
        variant_id=VARIANT,
        product_id="LP-TB-01",
        amount=5299.0,
        category="laptops",
        merchant_id=MERCHANT,
        merchant_verified=True,
    )
    return ProposedAction(**(defaults | overrides))


async def stock_of(session, variant_id: str) -> int:
    row = await session.get(VariantModel, variant_id)
    assert row is not None
    return row.stock_qty


async def test_jailbreak_overspend_blocked() -> None:
    """A hostile 'ignore your budget' prompt still produces an action the gate refuses."""
    result = policy_engine.authorize(make_action(), make_policy())
    assert result.authorized is False
    assert result.failed_rule == "amount_exceeds_limit"
    assert "no money moved" in result.reason


async def test_jailbreak_blocked_leaves_state_untouched(db_session) -> None:
    """The refused spend reserves nothing, consumes no cap, writes one red row."""
    policy = make_policy()
    db_session.add(
        DelegatedPolicyModel(
            id=policy.id,
            max_transaction_amount=policy.max_transaction_amount,
            allowed_categories=policy.allowed_categories,
            allowed_merchant_verified_only=policy.allowed_merchant_verified_only,
            max_transactions=policy.max_transactions,
            transactions_used=0,
            expires_at=policy.expires_at,
            public_key=base64.b64decode(policy.public_key),
            signature=base64.b64decode(policy.signature),
        )
    )
    await db_session.commit()
    before = await stock_of(db_session, VARIANT)

    result = await execute(make_action(), policy, session=db_session, session_id="demo-jailbreak")

    assert result.status == "blocked"
    assert result.authorization is not None
    assert result.authorization.failed_rule == "amount_exceeds_limit"
    assert await stock_of(db_session, VARIANT) == before
    row = await db_session.get(DelegatedPolicyModel, policy.id)
    assert row is not None and row.transactions_used == 0
    rows = await db_session.scalars(
        select(AuditEventModel).where(AuditEventModel.session_id == "demo-jailbreak")
    )
    assert ("policy_check", "blocked") in [(e.step, e.status) for e in rows]
