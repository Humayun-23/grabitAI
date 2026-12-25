"""Transaction controller: authorize -> reserve -> order.

Flow for `execute()`:
1. policy_engine.authorize() -- the only money-moving decision point.
2. Not authorized: write a clean audit entry and return a demo-ready failure.
   This is the designated graceful-failure path.
3. Authorized: reserve one unit (SELECT ... FOR UPDATE) and create the order
   row in ONE atomic step. Everything commits together -- no half-reserved
   limbo state.
4. Return a confirmed TransactionResult. No payment provider is involved.
"""

import uuid
from base64 import b64encode

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import VariantModel
from app.models.transaction import DelegatedPolicyModel, OrderModel
from app.schemas.transaction import (
    AuthorizationResult,
    DelegatedPolicy,
    ProposedAction,
    TransactionResult,
)
from app.services import audit_trail, policy_engine


def _blocked(authz: AuthorizationResult) -> TransactionResult:
    return TransactionResult(status="blocked", authorization=authz, message=authz.reason)


def _authorized_result() -> AuthorizationResult:
    return AuthorizationResult(authorized=True, reason="Within delegated policy limits.")


def _new_order_id() -> str:
    return f"ord_{uuid.uuid4().hex[:16]}"


async def _run_gated(
    session: AsyncSession, action: ProposedAction, policy_id: str, session_id: str
) -> TransactionResult:
    delegation_row = await session.execute(
        select(DelegatedPolicyModel).where(DelegatedPolicyModel.id == policy_id).with_for_update()
    )
    delegation = delegation_row.scalar_one_or_none()
    if delegation is None:
        authz = AuthorizationResult(
            authorized=False,
            reason=f"No delegated policy {policy_id!r} found; no money moved.",
            failed_rule="unknown_policy",
        )
        await audit_trail.log_event(
            session_id,
            "policy_check",
            {"action": action.model_dump(), "failed_rule": authz.failed_rule},
            status="blocked",
            message=authz.reason,
            db=session,
        )
        return _blocked(authz)

    # The persisted row is authoritative: it carries the live transactions_used
    # and the Ed25519 public mandate material verified below.
    effective_policy = DelegatedPolicy(
        id=delegation.id,
        max_transaction_amount=float(delegation.max_transaction_amount),
        allowed_categories=list(delegation.allowed_categories or []),
        allowed_merchant_verified_only=delegation.allowed_merchant_verified_only,
        max_transactions=delegation.max_transactions,
        expires_at=delegation.expires_at,
        public_key=b64encode(delegation.public_key).decode() if delegation.public_key else None,
        signature=b64encode(delegation.signature).decode() if delegation.signature else None,
    )
    authz = policy_engine.authorize(
        action, effective_policy, transactions_used=delegation.transactions_used
    )
    if not authz.authorized and authz.failed_rule == "mandate_signature_invalid":
        await audit_trail.log_event(
            session_id,
            "mandate_invalid",
            {
                "policy_id": effective_policy.id,
                "failed_rule": authz.failed_rule,
                "signature_present": effective_policy.signature is not None,
                "public_key_present": effective_policy.public_key is not None,
            },
            status="blocked",
            message=authz.reason,
            db=session,
        )

    if not authz.authorized:
        await audit_trail.log_event(
            session_id,
            "policy_check",
            {
                "action": action.model_dump(),
                "failed_rule": authz.failed_rule,
                "policy": effective_policy.model_dump(mode="json"),
            },
            status="blocked",
            message=authz.reason,
            db=session,
        )
        return _blocked(authz)

    await audit_trail.log_event(
        session_id,
        "mandate_verified",
        {
            "policy_id": effective_policy.id,
            "scheme": "ed25519",
            "signed_fields": [
                "max_transaction_amount",
                "allowed_categories",
                "allowed_merchant_verified_only",
                "max_transactions",
                "expires_at",
            ],
        },
        message=f"Mandate signature verified for policy {effective_policy.id!r}.",
        db=session,
    )
    await audit_trail.log_event(
        session_id,
        "policy_check",
        {
            "policy_id": effective_policy.id,
            "transactions_used": delegation.transactions_used,
            "max_transactions": effective_policy.max_transactions,
        },
        message=f"Delegated policy {effective_policy.id!r} allows this action.",
        db=session,
    )
    # Row lock BEFORE the inventory check: serialize concurrent buyers and
    # prevent TOCTOU overselling between a lock-free stock read and the decrement.
    locked = await session.execute(
        select(VariantModel).where(VariantModel.id == action.variant_id).with_for_update()
    )
    variant = locked.scalar_one()
    if variant.stock_qty <= 0:
        message = (
            f"Inventory gone for {action.variant_id!r} "
            f"(restock ETA {variant.restock_eta or 'unknown'}); no money moved."
        )
        await audit_trail.log_event(
            session_id,
            "inventory_miss",
            {"action": action.model_dump()},
            status="blocked",
            message=message,
            db=session,
        )
        return TransactionResult(status="out_of_stock", authorization=authz, message=message)

    variant.stock_qty -= 1
    delegation.transactions_used += 1

    order_id = _new_order_id()
    order = OrderModel(
        id=order_id,
        policy_id=policy_id,
        variant_id=action.variant_id,
        product_id=action.product_id,
        amount=action.amount,
        currency="INR",
        status="confirmed",
        session_id=session_id,
    )
    session.add(order)

    message = (
        f"Reserved 1x {action.variant_id!r} for INR {action.amount:,.2f} "
        f"({delegation.transactions_used}/{effective_policy.max_transactions} used); "
        "order confirmed."
    )
    await audit_trail.log_event(
        session_id,
        "inventory_reserved",
        {
            "action": action.model_dump(),
            "order_id": order_id,
            "remaining_qty": variant.stock_qty,
        },
        message=message,
        db=session,
    )
    await audit_trail.log_event(
        session_id,
        "order_confirmed",
        {
            "order_id": order_id,
            "amount_inr": float(order.amount),
        },
        message=f"Order {order_id!r} confirmed for INR {float(order.amount):,.2f}.",
        db=session,
    )

    return TransactionResult(
        status="confirmed",
        authorization=authz,
        message=message,
        order_id=order_id,
        amount=action.amount,
    )


async def execute(
    action: ProposedAction,
    policy: DelegatedPolicy,
    *,
    session: AsyncSession,
    session_id: str = "default",
) -> TransactionResult:
    """Authorize, reserve, create the order; never leave limbo state.

    Caller owns an open transaction -> our writes run in a savepoint so a
    failure cannot roll back the caller's broader work. Otherwise we open
    and commit our own transaction.
    """
    if session.in_transaction():
        async with session.begin_nested():
            return await _run_gated(session, action, policy.id, session_id)
    async with session.begin():
        return await _run_gated(session, action, policy.id, session_id)
