
import base64
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import VariantModel
from app.models.transaction import AuditEventModel, DelegatedPolicyModel
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import mandate_signing, policy_engine
from app.services.transaction_controller import execute

MERCHANT = "m-techbazaar"
VARIANT = "V-LP-TB-01-BASE"  # LP-TB-01 base config: 12 seeded units


def make_policy(**overrides) -> DelegatedPolicy:
    defaults = dict(
        id="delegation-1",
        max_transaction_amount=60000.0,
        allowed_categories=["laptops"],
        allowed_merchant_verified_only=True,
        max_transactions=1,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return mandate_signing.self_signed(DelegatedPolicy(**(defaults | overrides)))


def make_action(**overrides) -> ProposedAction:
    defaults = dict(
        variant_id=VARIANT,
        product_id="LP-TB-01",
        amount=52990.0,
        category="laptops",
        merchant_id=MERCHANT,
        merchant_verified=True,
    )
    return ProposedAction(**(defaults | overrides))


async def insert_policy(session: AsyncSession, policy: DelegatedPolicy) -> None:
    session.add(
        DelegatedPolicyModel(
            id=policy.id,
            max_transaction_amount=policy.max_transaction_amount,
            allowed_categories=policy.allowed_categories,
            allowed_merchant_verified_only=policy.allowed_merchant_verified_only,
            max_transactions=policy.max_transactions,
            transactions_used=0,
            expires_at=policy.expires_at,
            public_key=base64.b64decode(policy.public_key) if policy.public_key else None,
            signature=base64.b64decode(policy.signature) if policy.signature else None,
        )
    )
    await session.flush()


async def stock_of(session: AsyncSession, variant_id: str) -> int:
    row = await session.get(VariantModel, variant_id)
    assert row is not None
    return row.stock_qty


async def audit_types(session: AsyncSession) -> list[str]:
    rows = await session.scalars(
        select(AuditEventModel.step).order_by(AuditEventModel.sequence_number, AuditEventModel.id)
    )
    return list(rows)


# --- authorization unit behavior ----------------------------------------------


def test_authorize_within_policy_passes() -> None:
    result = policy_engine.authorize(make_action(), make_policy())
    assert result.authorized is True
    assert result.failed_rule is None


def test_authorize_unverified_merchant_blocked_when_required() -> None:
    action = make_action(merchant_verified=False)
    result = policy_engine.authorize(action, make_policy())
    assert result.authorized is False
    assert result.failed_rule == "merchant_not_verified"
    assert "no money moved" in result.reason


def test_category_allowlist_is_singular_insensitive() -> None:
    policy = make_policy(allowed_categories=["laptop"])
    assert policy_engine.authorize(make_action(), policy).authorized is True


# --- end-to-end gated execution ------------------------------------------------


async def test_execute_within_policy_reserves_inventory_and_audits(
    db_session: AsyncSession,
) -> None:
    policy = make_policy(max_transactions=2)
    await insert_policy(db_session, policy)

    result = await execute(make_action(), policy, session=db_session)
    await db_session.flush()

    assert result.status == "confirmed"
    assert result.order_id
    assert result.authorization.authorized is True
    assert await stock_of(db_session, VARIANT) == 11  # 12 seeded, one reserved
    delegation = await db_session.get(DelegatedPolicyModel, policy.id)
    assert delegation is not None and delegation.transactions_used == 1
    assert "inventory_reserved" in await audit_types(db_session)
    assert "order_confirmed" in await audit_types(db_session)


async def test_execute_over_amount_limit_blocks_and_touches_nothing(
    db_session: AsyncSession,
) -> None:
    policy = make_policy()
    await insert_policy(db_session, policy)
    action = make_action(amount=60000.01)

    result = await execute(action, policy, session=db_session)
    await db_session.flush()

    assert result.status == "blocked"
    assert result.authorization.failed_rule == "amount_exceeds_limit"
    assert "60,000" in result.message  # demo-ready, human-readable
    assert await stock_of(db_session, VARIANT) == 12  # untouched
    types = await audit_types(db_session)
    assert "policy_check" in types and "inventory_reserved" not in types


async def test_execute_wrong_category_blocked(db_session: AsyncSession) -> None:
    policy = make_policy()
    await insert_policy(db_session, policy)

    result = await execute(make_action(category="phones"), policy, session=db_session)
    await db_session.flush()

    assert result.status == "blocked"
    assert result.authorization.failed_rule == "category_not_allowed"
    assert await stock_of(db_session, VARIANT) == 12


async def test_expired_policy_blocks_everything(db_session: AsyncSession) -> None:
    policy = make_policy(expires_at=datetime.now(UTC) - timedelta(minutes=5))
    await insert_policy(db_session, policy)

    result = await execute(make_action(), policy, session=db_session)
    await db_session.flush()

    assert result.status == "blocked"
    assert result.authorization.failed_rule == "expired"
    assert await stock_of(db_session, VARIANT) == 12
    assert "policy_check" in await audit_types(db_session)


async def test_transaction_cap_enforced_across_executes(
    db_session: AsyncSession,
) -> None:
    policy = make_policy(max_transactions=1)
    await insert_policy(db_session, policy)

    first = await execute(make_action(), policy, session=db_session)
    second = await execute(make_action(), policy, session=db_session)
    await db_session.flush()
    assert first.status == "confirmed"
    assert second.status == "blocked"
    assert second.authorization.failed_rule == "transaction_limit_reached"
    # only ONE unit left the shelf despite two attempts
    assert await stock_of(db_session, VARIANT) == 11
