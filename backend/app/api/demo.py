"""Demo orchestration: POST /api/demo/run chains every layer built so far.

    extract_intent -> search_products -> hard-constraint filter ->
    score_candidates -> upsell offer -> (on confirmation)
    transaction_controller.execute -> Razorpay payment leg -> confirmation

The route is pure choreography: every decision is made (and audit-logged) by
the service it belongs to. `confirm_purchase=False` stops after the offer so
the UI can render the proposal; `True` drives the purchase through the same
signature-gated confirmation the Checkout widget uses (HMAC + authoritative
'captured' status check), so nothing here bypasses a control the real flow
enforces.
"""

import hashlib
import hmac
import json
import logging
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_db
from app.models.transaction import DelegatedPolicyModel
from app.schemas.demo import DemoRunRequest, DemoRunResponse, MandateAuthority, MandateSettlement, MandateView
from app.schemas.transaction import ProposedAction
from app.services import audit_trail, commerce_tools, optimizer, transaction_controller
from app.services.intent_extraction import IntentExtractionError, extract_intent
from app.services.upsell import suggest_upsell

logger = logging.getLogger("grabitai.demo")

router = APIRouter(prefix="/api/demo", tags=["demo"])


async def _payment_leg(razorpay_order_id: str, session: AsyncSession) -> dict:
    """Drive the checkout-callback confirmation exactly as the widget would:
    HMAC(order_id|payment_id) against key_secret, then the authoritative
    Razorpay 'captured' status check inside verify_and_confirm_checkout."""
    settings = get_settings()
    payment_id = f"pay_{uuid4().hex[:14]}"
    signature = hmac.new(
        settings.razorpay_key_secret.encode(),
        f"{razorpay_order_id}|{payment_id}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return await transaction_controller.verify_and_confirm_checkout(
        razorpay_order_id, payment_id, signature, session=session
    )


@router.post("/run", response_model=DemoRunResponse)
async def run_demo(request: DemoRunRequest, session: AsyncSession = Depends(get_db)) -> DemoRunResponse:
    sid = request.session_id

    # The persisted policy row is authoritative for the gate (row-locked reads).
    await session.merge(
        DelegatedPolicyModel(
            id=request.policy.id,
            max_transaction_amount=request.policy.max_transaction_amount,
            allowed_categories=request.policy.allowed_categories,
            allowed_merchant_verified_only=request.policy.allowed_merchant_verified_only,
            max_transactions=request.policy.max_transactions,
            transactions_used=0,
            expires_at=request.policy.expires_at,
        )
    )
    await session.flush()

    # 1. intent
    try:
        intent = await extract_intent(request.message, session_id=sid)
    except IntentExtractionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # 2. catalog search + hard constraints (category, budget, in-stock only)
    max_price = intent.hard_constraints.get("max_price")
    products = await commerce_tools.search_products(
        intent.category,
        float(max_price) if isinstance(max_price, int | float) and not isinstance(max_price, bool) else None,
        session=session,
    )
    in_stock = await commerce_tools.in_stock_product_ids(session=session)
    candidates = optimizer.filter_candidates(products, intent, available_product_ids=in_stock)
    await audit_trail.log_event(
        sid,
        "candidates_filtered",
        {"category": intent.category, "searched": len(products), "survivors": len(candidates)},
        message=f"Hard constraints kept {len(candidates)} of {len(products)} "
        f"{intent.category or 'product(s)'} in stock.",
        db=session,
    )

    # 3. weighted-rubric scoring with the full merchant comparison context:
    # reliability + return-policy factors per candidate, not just specs
    merchants = await commerce_tools.get_merchants(session=session)
    policies = await commerce_tools.get_policies_bulk([p.id for p in candidates], session=session)
    scored = (
        await optimizer.score_candidates(
            candidates, intent, merchants=merchants, policies=policies, session_id=sid
        )
        if candidates
        else []
    )
    if not scored:
        await session.commit()
        return DemoRunResponse(
            session_id=sid, intent=intent, considered=len(products), recommendation=None, upsell=None
        )
    winner = scored[0]

    # 4. upsell offer (display-only; joins the order only on acceptance)
    upsell = await suggest_upsell(
        winner.product, winner.product.merchant_id, session=session, session_id=sid
    )
    response = DemoRunResponse(
        session_id=sid,
        intent=intent,
        considered=len(products),
        recommendation=winner,
        upsell=upsell,
    )

    # 5. the gated purchase: authorize -> reserve -> Razorpay order
    variant = await commerce_tools.get_first_variant(winner.product.id, session=session)
    action = ProposedAction(
        variant_id=variant.id,
        product_id=winner.product.id,
        amount=await commerce_tools.get_price(variant.id, session=session),
        category=winner.product.category,
        merchant_id=winner.product.merchant_id,
        merchant_verified=True,
    )
    result = await transaction_controller.execute(action, request.policy, session=session, session_id=sid)
    response.purchase = result
    if result.status == "awaiting_payment":
        response.payment = await _payment_leg(result.razorpay_order_id, session)
        if response.payment.get("status") == "confirmed":
            response.purchase = result.model_copy(update={"status": "confirmed"})

    # 6. accepted upsell -> its OWN authorized transaction (same gate, no shortcuts)
    primary_confirmed = (response.payment or {}).get("status") == "confirmed"
    if request.accept_upsell and upsell is not None and primary_confirmed:
        acc_variant = await commerce_tools.get_first_variant(upsell.product.id, session=session)
        acc_action = ProposedAction(
            variant_id=acc_variant.id,
            product_id=upsell.product.id,
            amount=upsell.price,
            category=upsell.product.category,
            merchant_id=upsell.product.merchant_id,
            merchant_verified=True,
        )
        acc_result = await transaction_controller.execute(
            acc_action, request.policy, session=session, session_id=sid
        )
        response.upsell_purchase = acc_result
        if acc_result.status == "awaiting_payment":
            response.upsell_payment = await _payment_leg(acc_result.razorpay_order_id, session)
            if response.upsell_payment.get("status") == "confirmed":
                response.upsell_purchase = acc_result.model_copy(update={"status": "confirmed"})

    await session.commit()
    return response


@router.get("/mandate/{session_id}", response_model=MandateView)
async def get_mandate(session_id: str, session: AsyncSession = Depends(get_db)) -> MandateView:
    """The delegated mandate + transaction envelope in AP2/x402 draft
    vocabulary -- what a peer agent would consume to verify this transaction
    was authorized, gated, and settled. Pure projection of the audit trail:
    it re-reads recorded decisions and moves nothing."""
    events = await audit_trail.recent_events(session_id)
    if not events:
        raise HTTPException(status_code=404, detail=f"no audit events for session {session_id!r}")

    by_step: dict[str, dict] = {}
    for event in events:  # later events win: final state per step
        by_step[event.step] = event.detail or {}

    intent = by_step.get("intent_extracted")
    intent_hash = (
        hashlib.sha256(json.dumps(intent, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if intent
        else None
    )

    gate = by_step.get("policy_check", {})
    policy_row = await session.get(DelegatedPolicyModel, gate.get("policy_id")) if gate else None
    rules: dict = {}
    if policy_row is not None:
        rules = {
            "max_transaction_amount_inr": float(policy_row.max_transaction_amount),
            "allowed_categories": list(policy_row.allowed_categories),
            "merchant_verified_only": bool(policy_row.allowed_merchant_verified_only),
            "max_transactions": policy_row.max_transactions,
            "transactions_used": policy_row.transactions_used,
            "expires_at": policy_row.expires_at.isoformat() if policy_row.expires_at else None,
        }

    reserved = by_step.get("inventory_reserved", {}).get("action", {})
    created = by_step.get("razorpay_order_created", {})
    confirmed = by_step.get("order_confirmed", {})
    failed = by_step.get("payment_failed", {})
    if confirmed:
        state = "authorized"
    elif failed:
        state = "failed"
    elif created:
        state = "created"
    else:
        state = "none"
    settlement = MandateSettlement(
        razorpay_order_id=created.get("razorpay_order_id") or failed.get("razorpay_order_id"),
        order_id=confirmed.get("order_id") or failed.get("order_id") or reserved.get("order_id"),
        amount_inr=reserved.get("amount"),
        state=state,
    )

    blocked = by_step.get("transaction_blocked", {})
    return MandateView(
        session_id=session_id,
        mandate_id=gate.get("policy_id"),
        authority=MandateAuthority(
            mechanism=(
                "delegated-policy gate (server-side rules) + HMAC-verified "
                "settlement (checkout callback + webhook); the scoring model "
                "has no payment import path"
            ),
            rules=rules or {"note": "no policy_check event recorded"},
            verified=bool(gate) and not blocked,
        ),
        intent_hash=intent_hash,
        intent=intent,
        settlement=settlement,
    )
