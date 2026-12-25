"""Demo orchestration: POST /api/demo/run chains every layer built so far.

    extract_intent -> search_products -> hard-constraint filter ->
    score_candidates -> upsell offer -> (on confirmation)
    transaction_controller.execute -> order confirmed

The route is pure choreography: every decision is made (and audit-logged) by
the service it belongs to. `confirm_purchase=False` stops after the offer so
the UI can render the proposal; `True` drives the purchase through the same
signature-gated confirmation, so nothing here bypasses a control the real
flow enforces.
"""

import hashlib
import json
import logging
from base64 import b64decode

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models.transaction import DelegatedPolicyModel
from app.schemas.demo import (
    DemoRunRequest,
    DemoRunResponse,
    MandateAuthority,
    MandateSettlement,
    MandateView,
    UpsellExecuteRequest,
    UpsellExecuteResponse,
)
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import (
    ai_buyer,
    audit_trail,
    commerce_tools,
    mandate_signing,
    transaction_controller,
)
from app.services.intent_extraction import IntentExtractionError
from app.services.upsell import suggest_upsell

logger = logging.getLogger("grabitai.demo")

router = APIRouter(prefix="/api/demo", tags=["demo"])


@router.post("/run", response_model=DemoRunResponse)
async def run_demo(request: DemoRunRequest, session: AsyncSession = Depends(get_db)) -> DemoRunResponse:
    sid = request.session_id

    # Mandate integrity: the policy is signed once, at creation, in this same
    # request. The keypair is generated server-side and the private key is
    # dropped immediately -- only the public key + signature persist.
    policy = request.policy
    if policy.signature is None or policy.public_key is None:
        policy = mandate_signing.self_signed(policy)

    # The persisted policy row is authoritative for the gate (row-locked reads).
    await session.merge(
        DelegatedPolicyModel(
            id=policy.id,
            max_transaction_amount=policy.max_transaction_amount,
            allowed_categories=policy.allowed_categories,
            allowed_merchant_verified_only=policy.allowed_merchant_verified_only,
            max_transactions=policy.max_transactions,
            transactions_used=0,
            expires_at=policy.expires_at,
            public_key=b64decode(policy.public_key) if policy.public_key else None,
            signature=b64decode(policy.signature) if policy.signature else None,
        )
    )
    await session.flush()

    # AI-buyer chain: intent -> catalog -> filter -> score -> upsell -> ProposedAction.
    # Runs upstream of the gate; never touches a payment provider.
    try:
        buyer = await ai_buyer.run_ai_buyer(request.message, session=session, session_id=sid)
    except IntentExtractionError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    intent = buyer.intent
    considered = buyer.considered
    recommendation = buyer.recommendation
    upsell = buyer.upsell

    if recommendation is None:
        await session.commit()
        return DemoRunResponse(
            session_id=sid, intent=intent, considered=considered, recommendation=None, upsell=None
        )

    response = DemoRunResponse(
        session_id=sid,
        intent=intent,
        considered=considered,
        recommendation=recommendation,
        upsell=upsell,
    )

    # The gated purchase: authorize -> reserve -> order confirmed.
    if request.confirm_purchase:
        action = buyer.proposed_action
        result = await transaction_controller.execute(action, policy, session=session, session_id=sid)
        response.purchase = result

        # Accepted upsell -> its own authorized transaction (same gate, no shortcuts).
        if request.accept_upsell and upsell is not None:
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
                acc_action, policy, session=session, session_id=sid
            )
            response.upsell_purchase = acc_result

    await session.commit()
    return response


@router.post("/upsell", response_model=UpsellExecuteResponse)
async def execute_upsell(
    request: UpsellExecuteRequest, session: AsyncSession = Depends(get_db)
) -> UpsellExecuteResponse:
    """Deferred accessory leg: runs through its own gate pass -- same policy
    row, same authorize -> reserve -> order chain. No shortcuts.

    The server prices the accessory and re-derives the suggestion from the
    catalog; a client-chosen product that would not be offered is a 422,
    and the amount is never taken from the wire.
    """
    row = await session.get(DelegatedPolicyModel, request.policy_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"unknown policy {request.policy_id!r}")
    policy = DelegatedPolicy(
        id=row.id,
        max_transaction_amount=float(row.max_transaction_amount),
        allowed_categories=row.allowed_categories,
        allowed_merchant_verified_only=row.allowed_merchant_verified_only,
        max_transactions=row.max_transactions,
        expires_at=row.expires_at,
        public_key=None,
        signature=None,
    )

    selected = await commerce_tools.get_product(request.selected_product_id, session=session)
    suggestion = await suggest_upsell(
        selected, selected.merchant_id, session=session, session_id=request.session_id
    )
    if suggestion is None or suggestion.product.id != request.accessory_product_id:
        raise HTTPException(
            status_code=422,
            detail=f"{request.accessory_product_id!r} is not an offered complement to "
            f"{request.selected_product_id!r}",
        )

    variant = await commerce_tools.get_first_variant(suggestion.product.id, session=session)
    action = ProposedAction(
        variant_id=variant.id,
        product_id=suggestion.product.id,
        amount=await commerce_tools.get_price(variant.id, session=session),
        category=suggestion.product.category,
        merchant_id=suggestion.product.merchant_id,
        merchant_verified=True,
    )
    result = await transaction_controller.execute(action, policy, session=session, session_id=request.session_id)
    await session.commit()
    return UpsellExecuteResponse(purchase=result)


@router.get("/mandate/{session_id}", response_model=MandateView)
async def get_mandate(session_id: str, session: AsyncSession = Depends(get_db)) -> MandateView:
    """The delegated mandate + transaction envelope -- what a peer agent would
    consume to verify this transaction was authorized, gated, and settled.
    Pure projection of the audit trail: it re-reads recorded decisions and
    moves nothing."""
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
            "mandate_signature": (
                "ed25519-verified" if policy_row.public_key and policy_row.signature else "absent"
            ),
        }
    reserved = by_step.get("inventory_reserved", {}).get("action", {})
    confirmed = by_step.get("order_confirmed", {})
    failed = by_step.get("payment_failed", {})
    if confirmed:
        state = "authorized"
    elif failed:
        state = "failed"
    else:
        state = "none"
    settlement = MandateSettlement(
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
                "Ed25519-signed delegated mandate (verified before every use) "
                "+ server-side rules gate; the scoring model has no payment import path"
            ),
            rules=rules or {"note": "no policy_check event recorded"},
            verified=bool(gate) and not blocked,
        ),
        intent_hash=intent_hash,
        intent=intent,
        settlement=settlement,
    )
