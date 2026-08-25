"""Transaction controller: authorize -> reserve -> Razorpay order -> confirm/fail.

Flow for `execute()` (PROJECT_CONTEXT.md Section 3, Layer 3):
1. policy_engine.authorize() -- the only money-moving decision point.
2. Not authorized: write a clean audit entry and return a demo-ready failure.
   NO Razorpay call happens. This is the designated graceful-failure demo
   path (Section 13, "Policy violation").
3. Authorized: reserve one unit (SELECT ... FOR UPDATE) and create the order
   row + Razorpay test-mode order in ONE atomic step. If Razorpay setup fails
   for any reason, everything rolls back -- stock and policy counter restore
   automatically -- a durable audit entry records why, and the caller gets
   status="failed". There is no half-reserved limbo state.
4. The frontend receives razorpay_order_id + key_id for the Checkout widget.
   The order is confirmed ONLY by a signature-verified payment event
   (`confirm_payment`, called from webhook/checkout routes); a verified
   failure event releases the reservation instead (`fail_payment`,
   Section 13 "Payment failure").

Module boundaries (AGENTS.md hard rule): transaction_controller imports
policy_engine and razorpay_client; ai_buyer and optimizer must never import
razorpay_client.
"""

import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import VariantModel
from app.models.transaction import DelegatedPolicyModel, OrderModel
from app.schemas.transaction import (
    AuthorizationResult,
    DelegatedPolicy,
    ProposedAction,
    TransactionResult,
)
from app.services import audit_trail, commerce_tools, policy_engine, razorpay_client


class PaymentSetupError(RuntimeError):
    """Razorpay order creation failed inside the gate transaction; the
    reservation rolls back so stock/policy state stay consistent."""


def _blocked(authz: AuthorizationResult) -> TransactionResult:
    return TransactionResult(status="blocked", authorization=authz, message=authz.reason)


def _authorized_result() -> AuthorizationResult:
    return AuthorizationResult(authorized=True, reason="Within delegated policy limits.")


def _new_order_id() -> str:
    return f"ord_{uuid.uuid4().hex[:16]}"


async def _run_gated(session: AsyncSession, action: ProposedAction, policy_id: str) -> TransactionResult:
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
            session,
            event_type="policy_block",
            message=authz.reason,
            detail={"action": action.model_dump(), "failed_rule": authz.failed_rule},
        )
        return _blocked(authz)

    # The persisted row is authoritative: it carries the live transactions_used.
    effective_policy = DelegatedPolicy(
        id=delegation.id,
        max_transaction_amount=float(delegation.max_transaction_amount),
        allowed_categories=list(delegation.allowed_categories or []),
        allowed_merchant_verified_only=delegation.allowed_merchant_verified_only,
        max_transactions=delegation.max_transactions,
        expires_at=delegation.expires_at,
    )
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

    order_id = _new_order_id()
    order = OrderModel(
        id=order_id,
        policy_id=policy_id,
        variant_id=action.variant_id,
        product_id=action.product_id,
        amount=action.amount,
        currency="INR",
        status="reserved",
    )
    session.add(order)

    rp_order = await razorpay_client.create_order(action.amount, "INR", receipt_id=order_id)
    order.razorpay_order_id = rp_order["id"]
    order.status = "awaiting_payment"

    message = (
        f"Reserved 1x {action.variant_id!r} for INR {action.amount:,.2f}; "
        f"Razorpay order {rp_order['id']} awaiting payment "
        f"({delegation.transactions_used}/{effective_policy.max_transactions} used)."
    )
    await audit_trail.log_event(
        session,
        event_type="inventory_reserved",
        message=message,
        detail={
            "action": action.model_dump(),
            "order_id": order_id,
            "razorpay_order_id": rp_order["id"],
            "remaining_qty": variant.stock_qty,
        },
    )
    return TransactionResult(
        status="awaiting_payment",
        authorization=authz,
        message=message,
        order_id=order_id,
        razorpay_order_id=rp_order["id"],
        razorpay_key_id=get_settings().razorpay_key_id,
        amount=action.amount,
    )


async def _record_setup_failure(
    session: AsyncSession, action: ProposedAction, policy_id: str, exc: Exception
) -> TransactionResult:
    """Called AFTER the gate transaction rolled back: durable audit, clean result."""
    message = (
        f"Razorpay setup failed ({type(exc).__name__}); inventory reservation "
        "released, no money moved."
    )
    detail = {"action": action.model_dump(), "policy_id": policy_id}
    if session.in_transaction():
        await audit_trail.log_event(session, event_type="payment_setup_failed", message=message, detail=detail)
    else:
        async with session.begin():
            await audit_trail.log_event(session, event_type="payment_setup_failed", message=message, detail=detail)
    return TransactionResult(
        status="failed",
        authorization=_authorized_result(),
        message=message,
        amount=action.amount,
    )


async def execute(
    action: ProposedAction,
    policy: DelegatedPolicy,
    *,
    session: AsyncSession,
) -> TransactionResult:
    """Authorize, reserve, create the Razorpay order; never leave limbo state.

    Caller owns an open transaction -> our writes run in a savepoint so a
    Razorpay failure cannot roll back the caller's broader work. Otherwise we
    open and commit our own transaction.
    """
    try:
        if session.in_transaction():
            async with session.begin_nested():
                return await _run_gated(session, action, policy.id)
        async with session.begin():
            return await _run_gated(session, action, policy.id)
    except PaymentSetupError as exc:
        return await _record_setup_failure(session, action, policy.id, exc)


# --- payment outcome handlers (signature-verified events only) -----------------


async def _load_order_for_update(session: AsyncSession, razorpay_order_id: str) -> OrderModel | None:
    rows = await session.execute(
        select(OrderModel).where(OrderModel.razorpay_order_id == razorpay_order_id).with_for_update()
    )
    return rows.scalar_one_or_none()


async def confirm_payment(razorpay_order_id: str, razorpay_payment_id: str, *, session: AsyncSession) -> dict:
    """Mark an awaiting order confirmed. Idempotent: replays are no-ops.

    Callers MUST verify signatures first and should check the captured amount.
    """
    async with session.begin_nested():
        order = await _load_order_for_update(session, razorpay_order_id)
        if order is None:
            return {"status": "unknown_order"}
        if order.status == "confirmed":
            return {"status": "already_confirmed", "order_id": order.id}
        order.status = "confirmed"
        order.razorpay_payment_id = razorpay_payment_id
        message = (
            f"Order {order.id!r} CONFIRMED: INR {float(order.amount):,.2f} captured "
            f"(payment {razorpay_payment_id}). Reservation is now a committed sale."
        )
        await audit_trail.log_event(
            session,
            event_type="order_confirmed",
            message=message,
            detail={
                "order_id": order.id,
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
            },
        )
    return {"status": "confirmed", "order_id": order.id, "message": message}


async def fail_payment(razorpay_order_id: str, reason: str, *, session: AsyncSession) -> dict:
    """Release the reserved unit back to stock and mark the order failed.

    Refuses to touch already-confirmed orders (money captured -> never release).
    Idempotent for repeated failure notifications.
    """
    async with session.begin_nested():
        order = await _load_order_for_update(session, razorpay_order_id)
        if order is None:
            return {"status": "unknown_order"}
        if order.status == "confirmed":
            return {
                "status": "refused_confirmed",
                "order_id": order.id,
                "message": "Payment already captured; refusing to release inventory.",
            }
        if order.status == "failed":
            return {"status": "already_failed", "order_id": order.id}

        locked_variant = await session.execute(
            select(VariantModel).where(VariantModel.id == order.variant_id).with_for_update()
        )
        variant = locked_variant.scalar_one_or_none()
        released = False
        if variant is not None:
            variant.stock_qty += 1
            released = True

        delegation_row = await session.execute(
            select(DelegatedPolicyModel).where(DelegatedPolicyModel.id == order.policy_id).with_for_update()
        )
        delegation = delegation_row.scalar_one_or_none()
        if delegation is not None:
            delegation.transactions_used = max(0, delegation.transactions_used - 1)

        order.status = "failed"
        order.failure_reason = reason[:2000]
        message = (
            f"Order {order.id!r} FAILED ({reason}); "
            + ("reservation released back to stock; " if released else "")
            + "no money moved."
        )
        await audit_trail.log_event(
            session,
            event_type="payment_failed",
            message=message,
            detail={
                "order_id": order.id,
                "razorpay_order_id": razorpay_order_id,
                "reason": reason,
                "released": released,
            },
        )
    return {"status": "failed", "order_id": order.id, "released": released, "message": message}


async def verify_and_confirm_checkout(
    razorpay_order_id: str,
    razorpay_payment_id: str,
    signature: str,
    *,
    session: AsyncSession,
) -> dict:
    """Checkout-widget callback path: verify the HMAC, then confirm or fail.

    A bad signature -- or a payment whose authoritative status is not
    'captured' -- marks the order FAILED and releases the reservation: we do
    not hold units hostage to a payment we cannot trust (Section 13).
    """
    if not razorpay_client.verify_payment_signature(razorpay_payment_id, razorpay_order_id, signature):
        result = await fail_payment(
            razorpay_order_id,
            reason="checkout callback signature verification failed",
            session=session,
        )
        return {"status": "invalid_signature", **result}

    status = razorpay_client.get_payment_status(razorpay_payment_id)
    if status != "captured":
        result = await fail_payment(
            razorpay_order_id,
            reason=f"payment status is {status!r}, not 'captured'",
            session=session,
        )
        return {"status": "payment_not_captured", **result}

    return await confirm_payment(razorpay_order_id, razorpay_payment_id, session=session)
