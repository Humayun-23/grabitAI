"""Transaction controller: authorize -> reserve -> pay, in that order, gated.

Flow for `execute()` (PROJECT_CONTEXT.md Section 3, Layer 3):
1. policy_engine.authorize() -- the only money-moving decision point.
2. Not authorized: write a clean audit entry and return a demo-ready failure.
   NO Razorpay call happens. This is the designated graceful-failure demo
   path (Section 13, "Policy violation").
3. Authorized: reserve inventory -- check_inventory() for a clean availability
   read, then decrement stock under SELECT ... FOR UPDATE so two concurrent
   buyers cannot oversell the same unit. The delegated policy's
   transactions_used counter increments in the same transaction.

PROMPT 8 SEAM: after a successful reservation, execute() hands off to
razorpay_client to create and verify the payment. Until that prompt lands,
execution stops at status="reserved"; when razorpay_client arrives it is
imported HERE and nowhere else (AGENTS.md hard architectural rule).

Transaction ownership: when the caller passes a session with no open
transaction, execute() opens one and commits it atomically. When the caller
already has a transaction in flight, all writes join it and committing stays
the caller's job.
"""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import VariantModel
from app.models.transaction import DelegatedPolicyModel
from app.schemas.transaction import (
    AuthorizationResult,
    DelegatedPolicy,
    ProposedAction,
    TransactionResult,
)
from app.services import audit_trail, commerce_tools, policy_engine


def _policy_from_row(row: DelegatedPolicyModel) -> DelegatedPolicy:
    return DelegatedPolicy(
        id=row.id,
        max_transaction_amount=float(row.max_transaction_amount),
        allowed_categories=list(row.allowed_categories or []),
        allowed_merchant_verified_only=row.allowed_merchant_verified_only,
        max_transactions=row.max_transactions,
        expires_at=row.expires_at,
    )


def _blocked(authz: AuthorizationResult) -> TransactionResult:
    return TransactionResult(status="blocked", authorization=authz, message=authz.reason)


async def _run_gated(session: AsyncSession, action: ProposedAction, policy_id: str) -> TransactionResult:
    policy_row = await session.execute(
        select(DelegatedPolicyModel).where(DelegatedPolicyModel.id == policy_id).with_for_update()
    )
    delegation = policy_row.scalar_one_or_none()
    if delegation is None:
        authz = AuthorizationResult(
            authorized=False,
            reason=f"No delegated policy {policy_id!r} found; no money moved.",
            failed_rule="unknown_policy",
        )
        await audit_trail.log_event(
            session,
            event_type="policy_block",
            message=authz.reason,
            detail={"action": action.model_dump(), "failed_rule": authz.failed_rule},
        )
        return _blocked(authz)

    # The persisted row is authoritative: it carries the live transactions_used.
    effective_policy = _policy_from_row(delegation)
    authz = policy_engine.authorize(
        action, effective_policy, transactions_used=delegation.transactions_used
    )

    if not authz.authorized:
        await audit_trail.log_event(
            session,
            event_type="policy_block",
            message=authz.reason,
            detail={
                "action": action.model_dump(),
                "failed_rule": authz.failed_rule,
                "policy": effective_policy.model_dump(mode="json"),
            },
        )
        return _blocked(authz)

    availability = await commerce_tools.check_inventory(action.variant_id, session=session)
    if not availability.in_stock:
        message = (
            f"Inventory gone for {action.variant_id!r} "
            f"(restock ETA {availability.restock_eta or 'unknown'}); no money moved."
        )
        await audit_trail.log_event(
            session,
            event_type="inventory_miss",
            message=message,
            detail={"action": action.model_dump()},
        )
        return TransactionResult(status="out_of_stock", authorization=authz, message=message)

    # Row lock: serialize concurrent buyers on this exact variant.
    locked = await session.execute(
        select(VariantModel).where(VariantModel.id == action.variant_id).with_for_update()
    )
    variant = locked.scalar_one()
    variant.stock_qty -= 1
    delegation.transactions_used += 1

    message = (
        f"Reserved 1x {action.variant_id!r} for INR {action.amount:,.2f} "
        f"({delegation.transactions_used}/{effective_policy.max_transactions} "
        "transactions used on this delegation)."
    )
    await audit_trail.log_event(
        session,
        event_type="inventory_reserved",
        message=message,
        detail={
            "action": action.model_dump(),
            "remaining_qty": variant.stock_qty,
            "transactions_used": delegation.transactions_used,
        },
    )

    # PROMPT 8 SEAM: create + verify the Razorpay payment here via
    # razorpay_client and extend this result into paid/failed outcomes.
    # Nothing above moves money before authorization; nothing below exists yet.
    return TransactionResult(status="reserved", authorization=authz, message=message)


async def execute(
    action: ProposedAction,
    policy: DelegatedPolicy,
    *,
    session: AsyncSession,
) -> TransactionResult:
    """Authorize, then reserve one unit of the action's variant.

    Blocked actions never touch inventory or payments; their audit entries are
    written with the exact failed rule so the live timeline can highlight them.
    """
    if session.in_transaction():
        return await _run_gated(session, action, policy.id)
    async with session.begin():
        return await _run_gated(session, action, policy.id)
