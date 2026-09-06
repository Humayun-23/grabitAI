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
import inspect
import uuid
from base64 import b64encode
from decimal import Decimal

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
        # Signature verification is its own visible timeline line, distinct
        # from the generic policy_check gate result.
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
    availability = await commerce_tools.check_inventory(action.variant_id, session=session)
    if not availability.in_stock:
        message = (
            f"Inventory gone for {action.variant_id!r} "
            f"(restock ETA {availability.restock_eta or 'unknown'}); no money moved."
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
        session_id=session_id,
    )
    session.add(order)

    # Reservation is logged (inside the caller's tx) BEFORE the Razorpay
    # handoff so the trace reads reserve -> order created -> paid; the
    # razorpay event is emitted by the client at its own decision point.
    message = (
        f"Reserved 1x {action.variant_id!r} for INR {action.amount:,.2f} "
        f"({delegation.transactions_used}/{effective_policy.max_transactions} used); "
        "handing off to Razorpay."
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

    sig = inspect.signature(razorpay_client.create_order)
    supports_db = "db" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    )
    if supports_db:
        rp_order = await razorpay_client.create_order(
            action.amount, "INR", receipt_id=order_id, session_id=session_id, db=session
        )
    else:
        rp_order = await razorpay_client.create_order(
            action.amount, "INR", receipt_id=order_id, session_id=session_id
        )
    order.razorpay_order_id = rp_order["id"]
    order.status = "awaiting_payment"

    result_message = (
        f"Reserved 1x {action.variant_id!r} for INR {action.amount:,.2f}; "
        f"Razorpay order {rp_order['id']} awaiting payment "
        f"({delegation.transactions_used}/{effective_policy.max_transactions} used)."
    )
    return TransactionResult(
        status="awaiting_payment",
        authorization=authz,
        message=result_message,
        order_id=order_id,
        razorpay_order_id=rp_order["id"],
        razorpay_key_id=get_settings().razorpay_key_id,
        amount=action.amount,
    )


async def _record_setup_failure(
    session: AsyncSession, action: ProposedAction, policy_id: str, exc: Exception, session_id: str
) -> TransactionResult:
    """Called AFTER the gate transaction rolled back: durable audit, clean result."""
    message = (
        f"Razorpay setup failed ({type(exc).__name__}); inventory reservation "
        "released, no money moved."
    )
    detail = {"action": action.model_dump(), "policy_id": policy_id}
    if session.in_transaction():
        await audit_trail.log_event(
            session_id, "payment_setup_failed", detail, status="failed", message=message, db=session
        )
    else:
        async with session.begin():
            await audit_trail.log_event(
                session_id, "payment_setup_failed", detail, status="failed", message=message, db=session
            )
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
    session_id: str = "default",
) -> TransactionResult:
    """Authorize, reserve, create the Razorpay order; never leave limbo state.

    Caller owns an open transaction -> our writes run in a savepoint so a
    Razorpay failure cannot roll back the caller's broader work. Otherwise we
    open and commit our own transaction.
    """
    try:
        if session.in_transaction():
            async with session.begin_nested():
                return await _run_gated(session, action, policy.id, session_id)
        async with session.begin():
            return await _run_gated(session, action, policy.id, session_id)
    except razorpay_client.RazorpayError as exc:
        return await _record_setup_failure(session, action, policy.id, exc, session_id)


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
            order.session_id or "unattributed",
            "order_confirmed",
            {
                "order_id": order.id,
                "razorpay_order_id": razorpay_order_id,
                "razorpay_payment_id": razorpay_payment_id,
                "amount_inr": float(order.amount),
            },
            message=message,
            db=session,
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
            order.session_id or "unattributed",
            "payment_failed",
            {
                "order_id": order.id,
                "razorpay_order_id": razorpay_order_id,
                "reason": reason,
                "released": released,
            },
            status="failed",
            message=message,
            db=session,
        )
    return {"status": "failed", "order_id": order.id, "released": released, "message": message}


async def cancel_order(order_id: str, *, session: AsyncSession) -> dict:
    """Refund a CONFIRMED order: Razorpay refund first, then stock + cap restore.

    The row lock is held across the SDK call on purpose: a concurrent second
    cancel blocks on the lock, then sees `refunded` and returns
    `already_refunded` instead of double-refunding at Razorpay. Only
    `confirmed` orders hold captured money; every other status gets a clean
    refusal, never an exception. SDK failure leaves the order `confirmed`
    with a durable `refund_failed` entry.
    """
    async with session.begin_nested():
        rows = await session.execute(
            select(OrderModel).where(OrderModel.id == order_id).with_for_update()
        )
        order = rows.scalar_one_or_none()
        if order is None:
            return {"status": "unknown_order"}
        if order.status == "refunded":
            return {"status": "already_refunded", "order_id": order.id}
        if order.status != "confirmed":
            return {
                "status": "refused_unpaid",
                "order_id": order.id,
                "message": f"Order {order.id!r} is {order.status}; only confirmed orders hold captured money.",
            }
        sid = order.session_id or "unattributed"
        if not order.razorpay_payment_id:
            message = f"Order {order.id!r} is confirmed but has no payment id; cannot refund."
            await audit_trail.log_event(
                sid, "refund_failed", {"order_id": order.id, "reason": "missing_payment_id"},
                status="failed", message=message, db=session,
            )
            return {"status": "refund_failed", "order_id": order.id, "message": message}
        try:
            refund = await razorpay_client.create_refund(
                order.razorpay_payment_id, int(Decimal(str(order.amount)) * 100), session_id=sid
            )
        except razorpay_client.RazorpayError as exc:
            message = f"Order {order.id!r} refund failed ({exc}); order stays confirmed, no stock moved."
            await audit_trail.log_event(
                sid, "refund_failed", {"order_id": order.id, "reason": str(exc)},
                status="failed", message=message, db=session,
            )
            return {"status": "refund_failed", "order_id": order.id, "message": message}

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

        order.status = "refunded"
        message = (
            f"Order {order.id!r} REFUNDED: INR {float(order.amount):,.2f} returned "
            f"(refund {refund.get('id')}); "
            + ("unit back on the shelf. " if released else "")
        )
        await audit_trail.log_event(
            sid,
            "order_refunded",
            {
                "order_id": order.id,
                "razorpay_order_id": order.razorpay_order_id,
                "razorpay_payment_id": order.razorpay_payment_id,
                "razorpay_refund_id": refund.get("id"),
                "amount_inr": float(order.amount),
                "released": released,
            },
            message=message,
            db=session,
        )
    return {"status": "refunded", "order_id": order.id, "released": released, "message": message}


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
        return {**result, "status": "invalid_signature"}

    try:
        status = await razorpay_client.get_payment_status(razorpay_payment_id)
    except razorpay_client.RazorpayError as exc:
        result = await fail_payment(
            razorpay_order_id,
            reason=f"payment status unavailable: {exc}",
            session=session,
        )
        return {**result, "status": "payment_status_unavailable"}
    if status != "captured":
        result = await fail_payment(
            razorpay_order_id,
            reason=f"payment status is {status!r}, not 'captured'",
            session=session,
        )
        return {**result, "status": "payment_not_captured"}

    sid_row = await session.execute(
        select(OrderModel.session_id).where(OrderModel.razorpay_order_id == razorpay_order_id)
    )
    await audit_trail.log_event(
        sid_row.scalar_one_or_none() or "unattributed",
        "payment_verified",
        {"razorpay_order_id": razorpay_order_id, "razorpay_payment_id": razorpay_payment_id},
        message=f"Payment {razorpay_payment_id} signature verified and status 'captured'.",
        db=session,
    )
    return await confirm_payment(razorpay_order_id, razorpay_payment_id, session=session)
