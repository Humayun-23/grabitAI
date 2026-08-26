"""Agent-discovery manifest: machine-readable capability statement for
external AI buyers (NPCI UAP / AP2 / x402 vocabulary). Pure DB projection —
no LLM, no payment calls."""

from collections import defaultdict

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.models.commerce import MerchantModel, ProductModel

router = APIRouter(tags=["discovery"])


@router.get("/.well-known/ai-commerce.json")
async def ai_commerce_manifest(session: AsyncSession = Depends(get_db)) -> dict:
    rows = (
        await session.execute(
            select(ProductModel, MerchantModel).join(
                MerchantModel, ProductModel.merchant_id == MerchantModel.id
            )
        )
    ).all()

    categories: dict[str, int] = defaultdict(int)
    products = []
    for product, merchant in rows:
        categories[product.category] += 1
        products.append(
            {
                "id": product.id,
                "name": product.name,
                "category": product.category,
                "base_price": float(product.base_price),
                "merchant": {
                    "id": merchant.id,
                    "name": merchant.name,
                    "verified": merchant.verified,
                    "reliability_score": merchant.reliability_score,
                },
            }
        )

    return {
        "protocol": {
            "name": "NPCI UAP / AP2 Delegated Mandate",
            "mandate_analog": "AP2 Intent-Mandate",
            "signature": "Ed25519",
            "settlement": "x402-style HTTP payment callback",
        },
        "merchant": {
            "id": "grabitAI",
            "name": "TechBazaar federation (TechBazaar / Apex / QuickDeals)",
            "ai_buyer_optimized": True,
        },
        "catalog": {
            "currency": "INR",
            "categories": {k: {"count": v} for k, v in sorted(categories.items())},
            "products": products,
        },
        "mandate_policy_schema": {
            "max_transaction_amount": "float, INR cap per transaction",
            "allowed_categories": "list[str]",
            "allowed_merchant_verified_only": "bool",
            "max_transactions": "int",
            "expires_at": "ISO-8601",
            "signature": (
                "Ed25519 over canonical constraints; server self-signs when "
                "omitted, verifies before every purchase"
            ),
        },
        "payments": {
            "provider": "razorpay",
            "mode": "test",
            "currency": "INR",
            "checkout": (
                "hosted widget; server creates order, browser callback verified "
                "by HMAC-SHA256 + authoritative captured-status check"
            ),
            "guarantee": "failed/abandoned payment releases reserved inventory — no limbo",
        },
        "endpoints": {
            "run_agent": "POST /api/demo/run",
            "deferred_upsell": "POST /api/demo/upsell",
            "payment_callback": "POST /api/checkout/verify",
            "abandon": "POST /api/checkout/abandon",
            "search": "GET /api/commerce/search",
            "calculate_total": "POST /api/commerce/calculate-total",
            "audit_stream": "WS /ws/audit/{session_id}",
        },
    }
