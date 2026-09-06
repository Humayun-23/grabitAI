"""Razorpay test-mode client wrapper.

Thin seam over the Razorpay Python SDK. Everything money-adjacent funnels
through here; only transaction_controller (and the webhook routes) may import
this module -- AGENTS.md hard architectural rule.

Amount convention: this codebase speaks rupees (floats/Decimals); Razorpay's
API speaks paise (integers). create_order() converts at the boundary and
nowhere else.

Signature schemes (documented by Razorpay, verified server-side ALWAYS):
- Checkout callback: HMAC-SHA256("{order_id}|{payment_id}", key_secret)
  compared to the handler-reported signature.
- Webhooks:        HMAC-SHA256(raw_request_body, webhook_secret) compared to
  the X-Razorpay-Signature header. A missing/empty secret fails CLOSED.
"""

import asyncio
import hashlib
import hmac
import logging
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.services import audit_trail

logger = logging.getLogger("grabitai.razorpay")

_client = None


class RazorpayError(RuntimeError):
    """Raised for configuration problems or SDK failures on our side."""


def _get_client():
    global _client
    settings = get_settings()
    if not settings.razorpay_key_id or not settings.razorpay_key_secret:
        raise RazorpayError(
            "RAZORPAY_KEY_ID/RAZORPAY_KEY_SECRET not configured; cannot talk to Razorpay."
        )
    if _client is None:
        import razorpay  # lazy: only needed when payments are actually set up

        _client = razorpay.Client(auth=(settings.razorpay_key_id, settings.razorpay_key_secret))
    return _client


def _to_paise(amount) -> int:
    value = Decimal(str(amount)) * 100
    paise = int(value)
    if value != paise:  # never silently round money
        raise RazorpayError(f"Amount {amount} has sub-paise precision")
    return paise


def _hmac_hex(message: bytes | str, secret: str) -> str:
    data = message if isinstance(message, bytes) else message.encode()
    return hmac.new(secret.encode(), data, hashlib.sha256).hexdigest()


async def create_order(
    amount,
    currency: str = "INR",
    receipt_id: str = "",
    session_id: str = "default",
    *,
    db: AsyncSession | None = None,
) -> dict:
    """Create a Razorpay order. `amount` is in RUPEES; returns the order dict
    (id/status/amount in paise).

    The blocking SDK call runs in a worker thread (asyncio.to_thread) so the
    FastAPI event loop is never blocked. Every failure of this call -- missing
    config, missing package, SDK or network error -- crosses this seam as
    exactly one type (RazorpayError, cause preserved) so
    transaction_controller can roll the gate back to a clean state.
    """
    paise = _to_paise(amount)  # pure arithmetic: stays on the loop
    try:
        order = await asyncio.to_thread(_create_order_sync, paise, currency, receipt_id)
    except RazorpayError:
        raise
    except Exception as exc:  # SDK/network/config failures: one exception type across the seam
        logger.error("razorpay order creation failed for receipt %s: %s", receipt_id, exc)
        raise RazorpayError(f"{type(exc).__name__}: {exc}") from exc
    await audit_trail.log_event(
        session_id,
        "razorpay_order_created",
        {"razorpay_order_id": order.get("id"), "amount_paise": paise, "receipt": receipt_id},
        message=f"Razorpay order {order.get('id')} created for INR {amount:,.2f}.",
        db=db,
    )
    logger.info("razorpay order created: %s for receipt %s", order.get("id"), receipt_id)
    return order


async def create_refund(payment_id: str, amount_paise: int, *, session_id: str = "default") -> dict:
    """Refund a captured payment. `amount_paise` is exact; returns the refund dict.

    Same seam contract as `create_order`: worker-thread SDK call, every
    failure surfaces as exactly one RazorpayError so the controller can keep
    order state consistent.
    """
    try:
        refund = await asyncio.to_thread(_create_refund_sync, payment_id, amount_paise)
    except RazorpayError:
        raise
    except Exception as exc:
        logger.error("razorpay refund failed for payment %s: %s", payment_id, exc)
        raise RazorpayError(f"{type(exc).__name__}: {exc}") from exc
    await audit_trail.log_event(
        session_id,
        "razorpay_refund_issued",
        {"razorpay_payment_id": payment_id, "razorpay_refund_id": refund.get("id"), "amount_paise": amount_paise},
        message=f"Razorpay refund {refund.get('id')} issued for payment {payment_id}.",
    )
    logger.info("razorpay refund issued: %s for payment %s", refund.get("id"), payment_id)
    return refund


def _create_refund_sync(payment_id: str, amount_paise: int) -> dict:
    """Blocking SDK call; runs on a worker thread only."""
    return _get_client().payment.refund(payment_id, {"amount": amount_paise})


def _create_order_sync(paise: int, currency: str, receipt_id: str) -> dict:
    """Blocking SDK call; runs on a worker thread only."""
    return _get_client().order.create(
        {
            "amount": paise,
            "currency": currency,
            "receipt": receipt_id,
            "payment_capture": 1,  # auto-capture on payment in test mode flows
        }
    )


def verify_payment_signature(payment_id: str, order_id: str, signature: str) -> bool:
    """Checkout-callback scheme: HMAC(order_id|payment_id) vs key_secret."""
    secret = get_settings().razorpay_key_secret
    expected = _hmac_hex(f"{order_id}|{payment_id}", secret)
    return hmac.compare_digest(expected, signature or "")


def verify_webhook_signature(raw_body: bytes, signature: str) -> bool:
    """Webhook scheme: HMAC(raw body) vs webhook_secret. Fails closed."""
    secret = get_settings().razorpay_webhook_secret
    if not secret:
        logger.warning("webhook rejected: RAZORPAY_WEBHOOK_SECRET not configured")
        return False
    return hmac.compare_digest(_hmac_hex(raw_body, secret), signature or "")


async def get_payment_status(payment_id: str) -> str:
    """Fetch authoritative payment status from Razorpay ('captured', ...).

    The blocking SDK fetch runs in a worker thread (asyncio.to_thread).
    SDK/network failures cross this seam as RazorpayError, same as
    create_order -- callers fail closed through one exception type."""
    try:
        payment = await asyncio.to_thread(_fetch_payment_sync, payment_id)
    except RazorpayError:
        raise
    except Exception as exc:  # SDK/network failures: one exception type across the seam
        logger.error("razorpay payment fetch failed for %s: %s", payment_id, exc)
        raise RazorpayError(f"{type(exc).__name__}: {exc}") from exc
    return payment.get("status", "unknown")


def _fetch_payment_sync(payment_id: str) -> dict:
    """Blocking SDK call; runs on a worker thread only."""
    return _get_client().payment.fetch(payment_id)
