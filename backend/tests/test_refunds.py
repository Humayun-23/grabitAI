"""Refund lifecycle: cancel a CONFIRMED order through a stubbed Razorpay
refund; stock + delegation cap restored, metrics exclude refunded revenue."""

import base64
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from sqlalchemy import select

from app.models import VariantModel
from app.models.transaction import AuditEventModel, DelegatedPolicyModel, OrderModel
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import mandate_signing, merchant_metrics, razorpay_client
from app.services.transaction_controller import cancel_order, confirm_payment, execute, fail_payment

MERCHANT = "m-techbazaar"
VARIANT = "V-LP-TB-01-BASE"  # 12 seeded units
AMOUNT = 5299.0


def _policy(**overrides) -> DelegatedPolicy:
    defaults = dict(
        id="delegation-refund-1",
        max_transaction_amount=6000.0,
        allowed_categories=["laptops"],
        allowed_merchant_verified_only=True,
        max_transactions=2,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return mandate_signing.self_signed(DelegatedPolicy(**(defaults | overrides)))


async def _insert_policy(db_session, policy: DelegatedPolicy) -> None:
    db_session.add(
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
    await db_session.flush()


async def _confirmed_order(db_session, monkeypatch, session_id: str = "refund-s") -> OrderModel:
    """Gated purchase through to CONFIRMED, committed; route shares the session."""
    policy = _policy()

    async def _fake_order(amount, currency="INR", receipt_id="", session_id="default"):
        return {"id": f"order_fake_{receipt_id[-12:]}", "status": "created", "amount": int(amount * 100)}

    monkeypatch.setattr(razorpay_client, "create_order", _fake_order)
    await _insert_policy(db_session, policy)
    action = ProposedAction(
        variant_id=VARIANT, product_id="LP-TB-01", amount=AMOUNT,
        category="laptops", merchant_id=MERCHANT, merchant_verified=True,
    )
    result = await execute(action, policy, session=db_session, session_id=session_id)
    assert result.status == "awaiting_payment" and result.razorpay_order_id
    confirmed = await confirm_payment(result.razorpay_order_id, "pay_refund_1", session=db_session)
    assert confirmed["status"] == "confirmed"
    await db_session.commit()
    order = await db_session.get(OrderModel, result.order_id)
    assert order is not None
    return order


async def _stock(db_session) -> int:
    row = await db_session.get(VariantModel, VARIANT)
    assert row is not None
    return row.stock_qty


async def _used(db_session, policy_id: str) -> int:
    row = await db_session.get(DelegatedPolicyModel, policy_id)
    assert row is not None
    return row.transactions_used


async def _audit_types(db_session) -> list[str]:
    return list(await db_session.scalars(select(AuditEventModel.step)))


def _fake_refund(monkeypatch, calls: list, refund_id: str = "rfnd_test_1"):
    async def _fake(payment_id: str, amount_paise: int, *, session_id: str = "default"):
        calls.append({"payment_id": payment_id, "amount_paise": amount_paise})
        return {"id": refund_id, "status": "processed", "amount": amount_paise}

    monkeypatch.setattr(razorpay_client, "create_refund", _fake)


async def test_create_refund_seam_off_loop_and_exact_amount(monkeypatch) -> None:
    """Blocking SDK refund runs off the loop with the exact paise amount; SDK
    failures cross as RazorpayError with cause preserved."""
    loop_thread = threading.get_ident()
    seen: dict = {}

    class _Payment:
        def refund(self, payment_id, payload):
            seen["thread"] = threading.get_ident()
            seen["args"] = (payment_id, payload)
            return {"id": "rfnd_x", "status": "processed"}

    monkeypatch.setattr(razorpay_client, "_get_client", lambda: SimpleNamespace(payment=_Payment()))
    refund = await razorpay_client.create_refund("pay_x", 529900, session_id="refund-seam")
    assert refund["id"] == "rfnd_x"
    assert seen["args"] == ("pay_x", {"amount": 529900})
    assert seen["thread"] != loop_thread and threading.get_ident() == loop_thread


async def test_create_refund_wraps_sdk_errors(monkeypatch) -> None:
    class _Boom:
        def refund(self, payment_id, payload):
            raise RuntimeError("razorpay refund exploded")

    monkeypatch.setattr(razorpay_client, "_get_client", lambda: SimpleNamespace(payment=_Boom()))
    try:
        await razorpay_client.create_refund("pay_x", 100)
    except razorpay_client.RazorpayError as exc:
        assert isinstance(exc.__cause__, RuntimeError)
    else:  # pragma: no cover
        raise AssertionError("expected RazorpayError")


async def test_cancel_confirmed_restores_stock_and_cap(db_session, monkeypatch) -> None:
    calls: list = []
    _fake_refund(monkeypatch, calls)
    order = await _confirmed_order(db_session, monkeypatch)
    assert await _stock(db_session) == 11
    assert await _used(db_session, order.policy_id) == 1

    result = await cancel_order(order.id, session=db_session)
    await db_session.commit()

    assert result["status"] == "refunded"
    assert calls == [{"payment_id": "pay_refund_1", "amount_paise": 529900}]
    await db_session.refresh(order)
    assert order.status == "refunded"
    assert await _stock(db_session) == 12
    assert await _used(db_session, order.policy_id) == 0
    types = await _audit_types(db_session)
    assert "order_refunded" in types
    row = (await db_session.scalars(
        select(AuditEventModel).where(AuditEventModel.step == "order_refunded")
    )).one()
    assert row.status == "ok" and row.detail["razorpay_refund_id"] == "rfnd_test_1"


async def test_cancel_is_idempotent_no_double_release(db_session, monkeypatch) -> None:
    calls: list = []
    _fake_refund(monkeypatch, calls)
    order = await _confirmed_order(db_session, monkeypatch)

    first = await cancel_order(order.id, session=db_session)
    second = await cancel_order(order.id, session=db_session)
    await db_session.commit()

    assert first["status"] == "refunded"
    assert second["status"] == "already_refunded"
    assert len(calls) == 1  # Razorpay refunded exactly once
    assert await _stock(db_session) == 12


async def test_cancel_unpaid_order_refused(db_session, monkeypatch) -> None:
    calls: list = []
    _fake_refund(monkeypatch, calls)
    policy = _policy()

    async def _fake_order(amount, currency="INR", receipt_id="", session_id="default"):
        return {"id": f"order_fake_{receipt_id[-12:]}", "status": "created", "amount": int(amount * 100)}

    monkeypatch.setattr(razorpay_client, "create_order", _fake_order)
    await _insert_policy(db_session, policy)
    action = ProposedAction(
        variant_id=VARIANT, product_id="LP-TB-01", amount=AMOUNT,
        category="laptops", merchant_id=MERCHANT, merchant_verified=True,
    )
    result = await execute(action, policy, session=db_session, session_id="refund-unpaid")
    await db_session.commit()
    assert result.status == "awaiting_payment"

    refused = await cancel_order(result.order_id, session=db_session)
    await db_session.commit()

    assert refused["status"] == "refused_unpaid"
    assert calls == []  # no captured money, no refund attempted
    assert await _stock(db_session) == 11  # reservation still held


async def test_fail_confirmed_refused_then_cancel_refunds(db_session, monkeypatch) -> None:
    """fail_payment never touches captured money (refused_confirmed), so a
    later cancel still finds a confirmed order and refunds it exactly once."""
    calls: list = []
    _fake_refund(monkeypatch, calls)
    order = await _confirmed_order(db_session, monkeypatch, session_id="refund-fail")
    refused = await fail_payment(order.razorpay_order_id or "", reason="card declined", session=db_session)
    assert refused["status"] == "refused_confirmed"
    await db_session.commit()

    done = await cancel_order(order.id, session=db_session)
    await db_session.commit()

    assert done["status"] == "refunded"
    assert len(calls) == 1


async def test_refund_sdk_failure_keeps_confirmed(db_session, monkeypatch) -> None:
    order = await _confirmed_order(db_session, monkeypatch, session_id="refund-down")

    async def _boom(payment_id: str, amount_paise: int, *, session_id: str = "default"):
        raise razorpay_client.RazorpayError("Timeout: gateway unreachable")

    monkeypatch.setattr(razorpay_client, "create_refund", _boom)
    result = await cancel_order(order.id, session=db_session)
    await db_session.commit()

    assert result["status"] == "refund_failed"
    await db_session.refresh(order)
    assert order.status == "confirmed"  # money still captured; retry later
    assert await _stock(db_session) == 11
    assert await _used(db_session, order.policy_id) == 1
    types = await _audit_types(db_session)
    assert "refund_failed" in types


async def test_cancel_route(db_session, api_client, monkeypatch) -> None:
    calls: list = []
    _fake_refund(monkeypatch, calls)
    order = await _confirmed_order(db_session, monkeypatch, session_id="refund-http")

    resp = await api_client.post(f"/api/orders/{order.id}/cancel")
    assert resp.status_code == 200
    assert resp.json()["status"] == "refunded"

    replay = await api_client.post(f"/api/orders/{order.id}/cancel")
    assert replay.json()["status"] == "already_refunded"

    unknown = await api_client.post("/api/orders/no-such-order/cancel")
    assert unknown.json()["status"] == "unknown_order"


async def test_metrics_exclude_refunded_revenue(db_session, monkeypatch) -> None:
    calls: list = []
    _fake_refund(monkeypatch, calls)
    order = await _confirmed_order(db_session, monkeypatch, session_id="refund-metrics")
    await cancel_order(order.id, session=db_session)
    await db_session.commit()

    metrics = await merchant_metrics.growth_metrics(db_session)
    assert metrics.ai_orders_refunded == 1
    assert metrics.ai_refunded_inr == AMOUNT
    assert metrics.ai_orders_confirmed == 0  # refunded sale is not revenue
    assert metrics.ai_revenue_inr == 0.0
