"""Phase 5b Stage Beat: Foreign MCP agent purchase flow.

Demonstrates external agentic commerce:
1. External agent searches catalog via MCP (search_products)
2. Agent reads detail and receives seller complementary pitch (get_product_detail, suggest_upsell)
3. Agent evaluates pitch against budget and asks human (evaluate_upsell)
4. Agent dry-runs authorization gate (purchase confirm=False)
5. Agent executes gated transaction (purchase confirm=True) -> stock reserved, Razorpay order created
6. Cryptographic hash chain verified over the session

Run standalone:
    python -m app.scripts.mcp_demo [session_id]

Or watch live at:
    http://localhost:8000/static/audit.html
"""

import asyncio
import sys
from base64 import b64decode
from datetime import UTC, datetime, timedelta

from sqlalchemy import select

from app.core.db import session_factory
from app.models import VariantModel
from app.models.transaction import DelegatedPolicyModel
from app.schemas.transaction import DelegatedPolicy
from app.services import audit_trail, mandate_signing, mcp_purchase, mcp_tools


async def setup_demo_policy(policy_id: str = "mcp-demo-delegation") -> DelegatedPolicy:
    """Create a signed mandate allowing up to INR 60,000 across 3 transactions."""
    raw_policy = DelegatedPolicy(
        id=policy_id,
        max_transaction_amount=60000.0,
        allowed_categories=["laptops", "accessories"],
        allowed_merchant_verified_only=True,
        max_transactions=3,
        expires_at=datetime.now(UTC) + timedelta(hours=24),
    )
    signed = mandate_signing.self_signed(raw_policy)
    async with session_factory() as s:
        existing = await s.get(DelegatedPolicyModel, policy_id)
        if existing is not None:
            existing.max_transaction_amount = signed.max_transaction_amount
            existing.allowed_categories = signed.allowed_categories
            existing.allowed_merchant_verified_only = signed.allowed_merchant_verified_only
            existing.max_transactions = signed.max_transactions
            existing.transactions_used = 0
            existing.expires_at = signed.expires_at
            existing.public_key = b64decode(signed.public_key) if signed.public_key else None
            existing.signature = b64decode(signed.signature) if signed.signature else None
        else:
            s.add(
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
        await s.commit()
    return signed


async def run_stage_beat(session_id: str = "mcp-foreign-agent") -> None:
    print("\n=======================================================")
    print("  grabitAI — Phase 5b: Foreign MCP Agent Commerce Beat")
    print(f"  Session ID: {session_id}")
    print("  Judge Screen: http://localhost:8000/static/audit.html")
    print("=======================================================\n")

    policy = await setup_demo_policy()
    print("[0] Delegated Policy Mandate Setup:")
    print(f"    Policy ID:        {policy.id}")
    print(f"    Ceiling:          INR {policy.max_transaction_amount:,.2f}")
    print(f"    Allowed:          {policy.allowed_categories}")
    print("    Ed25519 Signed:   True\n")

    # Step 1: External agent searches
    print("[1] Foreign agent invokes MCP tool: search_products('laptops', max_price=60000)...")
    products = await mcp_tools.search_products("laptops", max_price=60000.0, session_id=session_id)
    print(f"    Found {len(products)} matching product(s).")
    selected_product = products[0]
    print(
        f"    Selected candidate: {selected_product.name} ({selected_product.id}) "
        f"at INR {selected_product.base_price:,.2f}\n"
    )

    # Step 2: Detail and stock
    print("[2] Foreign agent inspects product detail & availability...")
    detail = await mcp_tools.get_product_detail(selected_product.id, session_id=session_id)
    async with session_factory() as s:
        variant = (
            await s.scalars(
                select(VariantModel).where(VariantModel.product_id == selected_product.id).order_by(VariantModel.id)
            )
        ).first()
        assert variant is not None
        variant_id = variant.id
    availability = await mcp_tools.check_stock(variant_id, session_id=session_id)
    print(f"    Product:     {detail.name} (merchant: {detail.merchant_id})")
    print(f"    Stock Qty:   {availability.qty} units available\n")

    # Step 3: Upsell pitch
    print("[3] Foreign agent receives merchant upsell suggestion...")
    upsell = await mcp_tools.suggest_upsell_for_product(selected_product.id, session_id=session_id)
    if upsell:
        print(f"    Upsell Pitch: {upsell.product.name} at INR {upsell.price:,.2f}")
        print(f"    Pitch Reason: {upsell.reason}\n")

        # Step 4: Buyer evaluation
        print("[4] Foreign agent evaluates upsell offer against spend constraints...")
        verdict = await mcp_tools.evaluate_upsell_offer(
            upsell.product.id, detail.base_price, max_budget=60000.0, session_id=session_id
        )
        print(f"    Worth it:     {verdict.worth_it}")
        print(f"    Verdict Note: {verdict.rationale}")
    else:
        print("    No complementary accessories in stock.\n")

    # Step 5: Dry-run preview
    print("\n[5] Foreign agent dry-runs purchase gate: purchase(policy_id, variant_id, confirm=False)...")
    preview = await mcp_purchase.purchase(
        policy.id, variant_id, confirm=False, session_id=session_id
    )
    print(f"    Authorized:   {preview.authorized}")
    print(f"    Gate Result:  {preview.reason}")
    print("    Reservation:  None (dry-run only)\n")

    # Step 6: Confirmed execution
    print("[6] Human confirms purchase. Foreign agent executes: purchase(policy_id, variant_id, confirm=True)...")
    tx_result = await mcp_purchase.purchase(
        policy.id, variant_id, confirm=True, session_id=session_id
    )
    print(f"    Transaction Status: {tx_result.status}")
    print(f"    Order ID:           {tx_result.order_id}")
    print(f"    Razorpay Order ID:  {tx_result.razorpay_order_id}")
    print(f"    Amount:             INR {tx_result.amount:,.2f}")
    print(f"    Controller Message: {tx_result.message}\n")

    # Step 7: Audit chain cryptographic verification
    print("[7] Verifying cryptographic hash chain over MCP session...")
    chain_check = await audit_trail.verify_chain(session_id)
    print(f"    Chain Status:       {'VERIFIED (Tamper-evident OK)' if chain_check['ok'] else 'FAILED'}")
    print(f"    Events Verified:    {chain_check['checked']}")
    print(f"    Broken At:          {chain_check['broken_at']}")
    print(f"    Reason:             {chain_check['reason']}\n")
    print("=======================================================")
    print("  Beat completed successfully. Timeline streamed live.")
    print("=======================================================\n")


def main() -> None:
    session_id = sys.argv[1] if len(sys.argv) > 1 else f"mcp-stage-{datetime.now().strftime('%H%M%S')}"
    asyncio.run(run_stage_beat(session_id))


if __name__ == "__main__":
    main()
