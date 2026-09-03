"""Payment HTTP surface: Razorpay webhooks + checkout callback verification.

These routes are the ONLY paths that confirm an order, and both require a
verified signature before touching order state:
- POST /api/webhooks/razorpay  -- server-to-server events (HMAC of the raw
  body against RAZORPAY_WEBHOOK_SECRET)
- POST /api/checkout/verify    -- Checkout widget callback (HMAC of
  "order_id|payment_id" against key_secret), per Razorpay's documented scheme

A verified payment.captured confirms; payment.failed or any signature/
amount mismatch fails the order AND releases its inventory reservation.
"""

import json
import logging
from decimal import Decimal

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models.transaction import OrderModel
from app.services import audit_trail, razorpay_client, transaction_controller

logger = logging.getLogger("grabitai.payments")

webhook_router = APIRouter(prefix="/api/webhooks", tags=["webhooks"])
checkout_router = APIRouter(prefix="/api/checkout", tags=["checkout"])
orders_router = APIRouter(prefix="/api/orders", tags=["orders"])


class CheckoutVerifyRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    signature: str


class CheckoutAbandonRequest(BaseModel):
    razorpay_order_id: str


def _payment_entity(event: dict) -> dict:
    return (event.get("payload", {}).get("payment", {}) or {}).get("entity", {}) or {}


async def _attribute_session(session: AsyncSession, raw: bytes) -> str:
    """Best-effort session attribution for a webhook we are about to reject:
    the body may still name a razorpay order whose row knows its session."""
    try:
        entity = json.loads(raw).get("payload", {}).get("payment", {}).get("entity", {})
        rp_order_id = entity.get("order_id") or ""
        if rp_order_id:
            row = await session.execute(
                select(OrderModel.session_id).where(OrderModel.razorpay_order_id == rp_order_id)
            )
            sid = row.scalar_one_or_none()
            if sid:
                return sid
    except Exception:  # malformed/forged bodies must not break the 200-rejection path
        pass
    return "unattributed"


async def _order_amount_paise(session: AsyncSession, razorpay_order_id: str) -> Decimal | None:
    row = await session.execute(
        select(OrderModel.amount).where(OrderModel.razorpay_order_id == razorpay_order_id)
    )
    amount = row.scalar_one_or_none()
    return Decimal(str(amount)) * 100 if amount is not None else None


@webhook_router.post("/razorpay")
async def razorpay_webhook(request: Request, session: AsyncSession = Depends(get_db)) -> dict:
    raw = await request.body()
    signature = request.headers.get("x-razorpay-signature", "")

    if not razorpay_client.verify_webhook_signature(raw, signature):
        attributed = await _attribute_session(session, raw)
        await audit_trail.log_event(
            attributed,
            "webhook_rejected",
            {"signature_prefix": signature[:16]},
            status="blocked",
            message="Razorpay webhook rejected: signature verification failed.",
            db=session,
        )
        await session.commit()
        return {"status": "invalid_signature"}

    try:
        event = json.loads(raw)
    except json.JSONDecodeError:
        await session.commit()
        return {"status": "ignored", "reason": "unparseable body"}

    event_type = event.get("event", "")
    payment = _payment_entity(event)
    rp_order_id = payment.get("order_id") or ""
    rp_payment_id = payment.get("id") or ""
    if event_type not in {"payment.captured", "payment.failed"} or not (rp_order_id and rp_payment_id):
        await session.commit()
        return {"status": "ignored", "reason": f"unsupported event {event_type!r}"}

    if event_type == "payment.captured":
        expected_paise = await _order_amount_paise(session, rp_order_id)
        reported = payment.get("amount")
        if expected_paise is not None and reported is not None and Decimal(str(reported)) != expected_paise:
            result = await transaction_controller.fail_payment(
                rp_order_id,
                reason=f"captured amount {reported} != ordered {expected_paise} paise",
                session=session,
            )
            await session.commit()
            return {**result, "status": "amount_mismatch"}
        result = await transaction_controller.confirm_payment(rp_order_id, rp_payment_id, session=session)
    else:
        reason = str(payment.get("error_description") or payment.get("status") or "payment failed")
        result = await transaction_controller.fail_payment(rp_order_id, reason=reason, session=session)

    await session.commit()
    logger.info("webhook %s for %s -> %s", event_type, rp_order_id, result.get("status"))
    return {"status": "ok", "outcome": result.get("status"), "order_id": result.get("order_id")}


@checkout_router.post("/verify")
async def checkout_verify(
    payload: CheckoutVerifyRequest, session: AsyncSession = Depends(get_db)
) -> dict:
    """Checkout widget callback: verify HMAC(order|payment), then confirm/fail."""
    result = await transaction_controller.verify_and_confirm_checkout(
        payload.razorpay_order_id,
        payload.razorpay_payment_id,
        payload.signature,
        session=session,
    )
    await session.commit()
    return result


@checkout_router.post("/abandon")
async def checkout_abandon(payload: CheckoutAbandonRequest, session: AsyncSession = Depends(get_db)) -> dict:
    """Widget dismissed without paying: release the reservation immediately.

    Keeps the no-limbo guarantee on the live-checkout path — an abandoned
    widget never leaves a unit reserved. Idempotent via fail_payment's own
    state machine (already_failed / refused_confirmed / unknown_order).
    """
    result = await transaction_controller.fail_payment(
        payload.razorpay_order_id,
        reason="checkout abandoned before payment",
        session=session,
    )
    await session.commit()
    return result


@orders_router.post("/{order_id}/cancel")
async def cancel_order(order_id: str, session: AsyncSession = Depends(get_db)) -> dict:
    """Buyer-initiated cancel of a CONFIRMED order: Razorpay refund, then
    stock + delegation-cap restore. Clean state-machine results
    (already_refunded / refused_unpaid / unknown_order / refund_failed) —
    never a raw exception. Emits `order_refunded` (ok) or `refund_failed`."""
    result = await transaction_controller.cancel_order(order_id, session=session)
    await session.commit()
    return result
