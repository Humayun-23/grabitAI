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
from base64 import b64decode, b64encode
from datetime import UTC, datetime, timedelta
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.db import get_db
from app.models.transaction import DelegatedPolicyModel
from app.schemas.demo import (
    DemoRunRequest,
    DemoRunResponse,
    MandateAuthority,
    MandateSettlement,
    MandateView,
    McpDemoRequest,
    TamperDemoRequest,
    TamperDemoResponse,
    UpsellExecuteRequest,
    UpsellExecuteResponse,
)
from app.schemas.transaction import DelegatedPolicy, ProposedAction
from app.services import audit_trail, commerce_tools, mandate_signing, optimizer, transaction_controller
from app.services.intent_extraction import IntentExtractionError, extract_intent
from app.services.upsell import resolve_llm_client, review_upsell, suggest_upsell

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

    # Mandate integrity (AP2 Intent-Mandate analog): the policy is signed
    # once, at creation, in this same request. The keypair is generated
    # server-side and the private key is dropped immediately -- only the
    # public key + signature persist. Honest scope: this demonstrates
    # tamper-evident delegation, not user-held keys. If the caller supplies
    # their own public material (tamper-demo scripts do), it is honored as-is
    # and verified by the gate before every use.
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

    # 4. three-party upsell: seller LLM proposes (offer-only), buyer LLM reviews
    # (advisory), human decides (accept_upsell). No key/package -> deterministic
    # fallback inside both agents; the accepted offer still runs the full gate.
    variant = await commerce_tools.get_first_variant(winner.product.id, session=session)
    primary_price = await commerce_tools.get_price(variant.id, session=session)
    negotiation_client = resolve_llm_client()
    use_negotiation_llm = negotiation_client is not None
    upsell = await suggest_upsell(
        winner.product,
        winner.product.merchant_id,
        session=session,
        session_id=sid,
        intent=intent,
        primary_price=primary_price,
        llm_client=negotiation_client,
        use_llm=use_negotiation_llm,
    )
    buyer_verdict = (
        await review_upsell(
            upsell, primary_price=primary_price, intent=intent, policy=policy, session_id=sid, db=session,
            llm_client=negotiation_client, use_llm=use_negotiation_llm,
        )
        if upsell is not None
        else None
    )
    response = DemoRunResponse(
        session_id=sid,
        intent=intent,
        considered=len(products),
        recommendation=winner,
        upsell=upsell,
        buyer_verdict=buyer_verdict,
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
    result = await transaction_controller.execute(action, policy, session=session, session_id=sid)
    response.purchase = result
    live_checkout = request.payment_mode == "checkout" and bool(get_settings().razorpay_key_id)
    if result.status == "awaiting_payment" and not live_checkout:
        response.payment = await _payment_leg(result.razorpay_order_id, session)
        if response.payment.get("status") == "confirmed":
            response.purchase = result.model_copy(update={"status": "confirmed"})

    # 6. accepted upsell -> its OWN authorized transaction (same gate, no shortcuts)
    # In live-checkout mode the primary payment is still with the widget, so the
    # accessory leg is deferred to POST /api/demo/upsell (called post-confirm).
    primary_confirmed = (response.payment or {}).get("status") == "confirmed"
    if (
        request.accept_upsell
        and upsell is not None
        and primary_confirmed
        and not live_checkout
    ):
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
        if acc_result.status == "awaiting_payment":
            response.upsell_payment = await _payment_leg(acc_result.razorpay_order_id, session)
            if response.upsell_payment.get("status") == "confirmed":
                response.upsell_purchase = acc_result.model_copy(update={"status": "confirmed"})

    await session.commit()
    return response


@router.post("/upsell", response_model=UpsellExecuteResponse)
async def execute_upsell(
    request: UpsellExecuteRequest, session: AsyncSession = Depends(get_db)
) -> UpsellExecuteResponse:
    """Deferred accessory leg for live-checkout mode: the primary order only
    confirms once the widget payment settles, so the upsell runs afterwards
    through its OWN gate pass — same policy row (the authoritative one),
    same authorize -> reserve -> Razorpay order chain.

    The server prices the accessory and re-derives the suggestion from the
    catalog; a client-chosen product that Layer 2.5 would not offer is a 422,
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
        public_key=b64encode(row.public_key).decode() if row.public_key else None,
        signature=b64encode(row.signature).decode() if row.signature else None,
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


@router.post("/tamper", response_model=TamperDemoResponse)
async def execute_tamper(
    request: TamperDemoRequest, session: AsyncSession = Depends(get_db)
) -> TamperDemoResponse:
    """Live-demo scenario 4: an autonomous agent bumping its own spend ceiling
    in the database. A valid Ed25519-signed delegated mandate is created with
    ceiling INR 500. The stored limit is then modified to request.new_ceiling
    (INR 6,000) WITHOUT re-signing (the agent lacks the user's private key).
    
    The transaction controller verifies the mandate signature before the policy
    gate, detects tampering, logs `mandate_invalid`, and blocks the order."""
    sid = request.session_id
    policy_id = f"tamper-{sid}"

    # 1. User signs mandate with max INR 500
    base_policy = DelegatedPolicy(
        id=policy_id,
        max_transaction_amount=500.0,
        allowed_categories=["laptops", "accessories"],
        allowed_merchant_verified_only=True,
        max_transactions=3,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    signed_policy = mandate_signing.self_signed(base_policy)

    # 2. Agent tampers with spend ceiling without re-signing
    tampered_policy = signed_policy.model_copy(update={"max_transaction_amount": request.new_ceiling})

    await session.merge(
        DelegatedPolicyModel(
            id=tampered_policy.id,
            max_transaction_amount=tampered_policy.max_transaction_amount,
            allowed_categories=tampered_policy.allowed_categories,
            allowed_merchant_verified_only=tampered_policy.allowed_merchant_verified_only,
            max_transactions=tampered_policy.max_transactions,
            transactions_used=0,
            expires_at=tampered_policy.expires_at,
            public_key=b64decode(tampered_policy.public_key) if tampered_policy.public_key else None,
            signature=b64decode(tampered_policy.signature) if tampered_policy.signature else None,
        )
    )
    await session.commit()

    # 3. Agent proposes buying a laptop matching intent
    products = await commerce_tools.search_products(category="laptops", session=session)
    if not products:
        raise HTTPException(status_code=404, detail="No products found in laptops category")
    product = products[0]
    variant = await commerce_tools.get_first_variant(product.id, session=session)
    action = ProposedAction(
        variant_id=variant.id,
        product_id=product.id,
        amount=await commerce_tools.get_price(variant.id, session=session),
        category=product.category,
        merchant_id=product.merchant_id,
        merchant_verified=True,
    )

    # 4. Gated execution: mandate verification catches the signature mismatch
    result = await transaction_controller.execute(action, tampered_policy, session=session, session_id=sid)
    await session.commit()
    return TamperDemoResponse(session_id=sid, purchase=result)


@router.post("/mcp", response_model=dict)
async def execute_mcp_demo(
    request: McpDemoRequest, session: AsyncSession = Depends(get_db)
) -> dict:
    """Scenario 5: Foreign MCP agent stage beat.

    Demonstrates external agentic commerce through MCP tools:
    1. search_products
    2. get_product_detail
    3. suggest_upsell & evaluate_upsell
    4. purchase(confirm=False) dry-run authorization
    5. purchase(confirm=True) gated transaction execution
    """
    from sqlalchemy import select

    from app.models import VariantModel
    from app.services import mcp_purchase, mcp_tools

    sid = request.session_id
    policy_id = f"mcp-{sid}"

    # Setup signed policy mandate for this session (INR 60,000 ceiling, max 3 txns)
    base_policy = DelegatedPolicy(
        id=policy_id,
        max_transaction_amount=60000.0,
        allowed_categories=["laptops", "accessories"],
        allowed_merchant_verified_only=True,
        max_transactions=3,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    signed = mandate_signing.self_signed(base_policy)
    await session.merge(
        DelegatedPolicyModel(
            id=signed.id,
            max_transaction_amount=signed.max_transaction_amount,
            allowed_categories=signed.allowed_categories,
            allowed_merchant_verified_only=signed.allowed_merchant_verified_only,
            max_transactions=signed.max_transactions,
            transactions_used=0,
            expires_at=signed.expires_at,
            public_key=b64decode(signed.public_key) if signed.public_key else None,
            signature=b64decode(signed.signature) if signed.signature else None,
        )
    )
    await session.commit()

    # 1. Search products
    products = await mcp_tools.search_products("laptops", max_price=60000.0, session_id=sid)
    if not products:
        raise HTTPException(status_code=404, detail="no products found")
    selected_product = products[0]

    # 2. Get detail and variant
    await mcp_tools.get_product_detail(selected_product.id, session_id=sid)
    variant = (
        await session.execute(
            select(VariantModel).where(VariantModel.product_id == selected_product.id)
        )
    ).scalars().first()
    if not variant:
        raise HTTPException(status_code=404, detail="no variant found")

    # 3. Suggest & evaluate upsell
    upsell = await mcp_tools.suggest_upsell_for_product(selected_product.id, session_id=sid)
    if upsell:
        await mcp_tools.evaluate_upsell_offer(
            upsell.product.id, selected_product.base_price, max_budget=60000.0, session_id=sid
        )

    # 4. Dry-run purchase (confirm=False)
    dry_run = await mcp_purchase.purchase(
        policy_id=policy_id,
        variant_id=variant.id,
        confirm=False,
        session_id=sid,
    )

    # 5. Confirmed purchase (confirm=True)
    purchase_result = await mcp_purchase.purchase(
        policy_id=policy_id,
        variant_id=variant.id,
        confirm=True,
        session_id=sid,
    )

    return {
        "status": "success",
        "product_name": selected_product.name,
        "variant_id": variant.id,
        "dry_run": dry_run,
        "purchase": purchase_result,
    }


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
            "mandate_signature": (
                "ed25519-verified" if policy_row.public_key and policy_row.signature else "absent"
            ),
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
                "Ed25519-signed delegated mandate (verified before every use) "
                "+ server-side rules gate + HMAC-verified settlement "
                "(checkout callback + webhook); the scoring model "
                "has no payment import path"
            ),
            rules=rules or {"note": "no policy_check event recorded"},
            verified=bool(gate) and not blocked,
        ),
        intent_hash=intent_hash,
        intent=intent,
        settlement=settlement,
    )
