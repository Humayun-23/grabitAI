"""Seed the database with TechBazaar and a deliberately varied laptop catalog.

Run: .venv/bin/python -m app.scripts.seed   (from backend/)

Variety is intentional — it is what makes intent-based selection meaningful:
- high-battery/low-gaming vs low-battery/high-gaming
- ₹35,000–₹65,000 price spread
- excellent / average / poor return policies
- two out-of-stock variants with restock ETAs

The script drops and recreates all tables: dev-only, deterministic.
"""

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import Base, engine, session_factory
from app.models import FulfillmentOptionModel, MerchantModel, PolicyModel, ProductModel, VariantModel
from app.models.transaction import AuditEventModel, AuditSessionCounterModel, OrderModel

logger = logging.getLogger("grabitai.seed")

TECHBAZAAR = "m-techbazaar"


def _merchant_rows() -> list[MerchantModel]:
    # Fresh instances per call: ORM objects must never be reused across sessions.
    return [
        MerchantModel(
            id=TECHBAZAAR,
            name="TechBazaar",
            verified=True,
            reliability_score=0.87,
            return_policy_summary="Window and refund type vary by product; see per-product policy.",
            avg_fulfillment_days=3,
        ),
        MerchantModel(
            id="m-apex",
            name="Apex Tech Store",
            verified=True,
            reliability_score=0.95,
            return_policy_summary="30-day full-refund returns on everything; free cancellation before dispatch.",
            avg_fulfillment_days=1,
        ),
        MerchantModel(
            id="m-quickdeals",
            name="QuickDeals Electronics",
            verified=True,
            reliability_score=0.70,
            return_policy_summary="All sales final: no returns, no refunds, no cancellation.",
            avg_fulfillment_days=5,
        ),
    ]


def _product(entry: dict[str, Any], merchant_id: str) -> list[Base]:
    pid = entry["id"]
    rows: list[Base] = [
        ProductModel(
            id=pid,
            merchant_id=merchant_id,
            name=entry["name"],
            description=entry["description"],
            category=entry.get("category", "laptops"),
            base_price=Decimal(str(entry["base_price"])),
            currency="INR",
            images=[f"https://cdn.grabitai.example/{pid.lower()}-1.jpg"],
            extensions={"electronics": entry["electronics"]} if "electronics" in entry else {},
            accessory_for_categories=entry.get("accessory_for_categories", []),
            provenance={},
        ),
        PolicyModel(product_id=pid, **entry["policy"]),
    ]
    rows += [
        VariantModel(
            id=v["id"],
            product_id=pid,
            attributes={"config": v["config"]},
            price_delta=Decimal(str(v.get("price_delta", 0))),
            stock_qty=v["stock_qty"],
            restock_eta=v.get("restock_eta"),
        )
        for v in entry["variants"]
    ]
    rows += [
        FulfillmentOptionModel(product_id=pid, method=f["method"], eta_days=f["eta_days"], cost=Decimal(str(f["cost"])))
        for f in entry["fulfillment"]
    ]
    return rows


EXCELLENT_POLICY = {"return_window_days": 30, "refund_type": "full", "cancellation_allowed": True}
AVERAGE_POLICY = {"return_window_days": 15, "refund_type": "partial", "cancellation_allowed": True}
POOR_POLICY = {"return_window_days": 7, "refund_type": "none", "cancellation_allowed": False}

STANDARD_EXPRESS = [
    {"method": "standard", "eta_days": 4, "cost": 0},
    {"method": "express", "eta_days": 1, "cost": 499},
]
STANDARD_ONLY = [{"method": "standard", "eta_days": 5, "cost": 0}]

# Laptop B, sold by THREE competing verified merchants — the federated
# discovery showcase. Identical hardware, a trust spread across terms:
# Apex 0.95 reliability, 1-day delivery, 30-day full-refund returns;
# TechBazaar 0.87, balanced 15-day partial-refund returns; QuickDeals 0.70,
# cheapest, all-sales-final, lowest reliability. Merchant factors decide.
CROSS_MERCHANT_LAPTOPS: list[dict[str, Any]] = [
    {
        "id": "LP-APX-01",
        "merchant_id": "m-apex",
        "name": "Apex Book B 14",
        "description": "Apex Tech Store's Laptop B: 1-day express delivery, 30-day full-refund returns.",
        "base_price": 56000,
        "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 12.0, "gaming_benchmark_score": 2600},
        "policy": {"return_window_days": 30, "refund_type": "full", "cancellation_allowed": True},
        "fulfillment": [{"method": "express", "eta_days": 1, "cost": 0}],
        "variants": [{"id": "V-LP-APX-01", "config": "16GB/512GB", "stock_qty": 8}],
    },
    {
        "id": "LP-QD-01",
        "merchant_id": "m-quickdeals",
        "name": "QuickDeals Book B 14",
        "description": "QuickDeals Electronics' Laptop B: lowest price, 5-day delivery, all sales final.",
        "base_price": 53500,
        "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 12.0, "gaming_benchmark_score": 2600},
        "policy": {"return_window_days": 0, "refund_type": "none", "cancellation_allowed": False},
        "fulfillment": [{"method": "standard", "eta_days": 5, "cost": 0}],
        "variants": [{"id": "V-LP-QD-01", "config": "16GB/512GB", "stock_qty": 6}],
    },
    {
        "id": "LP-TB-B14",
        "name": "TechBazaar Book B 14",
        "description": "TechBazaar's Laptop B: balanced terms — 15-day partial-refund returns, 1-4 day delivery.",
        "base_price": 54800,
        "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 12.0, "gaming_benchmark_score": 2600},
        "policy": AVERAGE_POLICY,
        "fulfillment": STANDARD_EXPRESS,
        "variants": [{"id": "V-LP-TB-B14", "config": "16GB/512GB", "stock_qty": 7}],
    },
]
# (name, price, battery_h, gaming_score, ram, storage, policy, fulfillment, variants)
CATALOG: list[dict[str, Any]] = [
    {
        "id": "LP-TB-01",
        "name": "BatteryMax Pro 14",
        "description": "Ultraportable tuned for 18-hour battery life; integrated graphics only.",
        "base_price": 52990,
        "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 18.0, "gaming_benchmark_score": 1800},
        "policy": EXCELLENT_POLICY,
        "fulfillment": STANDARD_EXPRESS,
        "variants": [
            {"id": "V-LP-TB-01-BASE", "config": "16GB/512GB", "stock_qty": 12},
            {"id": "V-LP-TB-01-UP", "config": "32GB/1TB", "price_delta": 4000, "stock_qty": 4},
        ],
    },
    {
        "id": "LP-TB-02",
        "name": "GameBeast 15",
        "description": "High-refresh gaming machine; heavy chassis, short battery runtime.",
        "base_price": 64990,
        "electronics": {"ram_gb": 16, "storage_gb": 1024, "battery_hours": 4.0, "gaming_benchmark_score": 5800},
        "policy": POOR_POLICY,
        "fulfillment": STANDARD_EXPRESS,
        "variants": [{"id": "V-LP-TB-02-BASE", "config": "16GB/1TB", "stock_qty": 2}],
    },
    {
        "id": "LP-TB-03",
        "name": "OfficeLite 13",
        "description": "Budget office ultrabook with all-day endurance.",
        "base_price": 38999,
        "electronics": {"ram_gb": 8, "storage_gb": 256, "battery_hours": 16.0, "gaming_benchmark_score": 1200},
        "policy": AVERAGE_POLICY,
        "fulfillment": STANDARD_ONLY,
        "variants": [
            {"id": "V-LP-TB-03-BASE", "config": "8GB/256GB", "stock_qty": 20},
            {"id": "V-LP-TB-03-UP", "config": "16GB/512GB", "price_delta": 3500, "stock_qty": 8},
        ],
    },
    {
        "id": "LP-TB-04",
        "name": "CreatorBook 16",
        "description": "Content-creation powerhouse; strong GPU, modest battery.",
        "base_price": 61500,
        "electronics": {"ram_gb": 32, "storage_gb": 1024, "battery_hours": 6.0, "gaming_benchmark_score": 5200},
        "policy": {"return_window_days": 10, "refund_type": "partial", "cancellation_allowed": False},
        "fulfillment": STANDARD_EXPRESS,
        "variants": [{"id": "V-LP-TB-04-BASE", "config": "32GB/1TB", "stock_qty": 0, "restock_eta": "2026-09-05"}],
    },
    {
        "id": "LP-TB-05",
        "name": "StudyAir 14",
        "description": "Student favourite: light, cool-running, exceptional battery.",
        "base_price": 44500,
        "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 17.0, "gaming_benchmark_score": 1500},
        "policy": EXCELLENT_POLICY,
        "fulfillment": STANDARD_EXPRESS,
        "variants": [{"id": "V-LP-TB-05-BASE", "config": "16GB/512GB", "stock_qty": 15}],
    },
    {
        "id": "LP-TB-06",
        "name": "TitanX Gaming 17",
        "description": "Desktop-replacement gaming rig; negligible battery runtime.",
        "base_price": 59990,
        "electronics": {"ram_gb": 32, "storage_gb": 2048, "battery_hours": 3.5, "gaming_benchmark_score": 6100},
        "policy": POOR_POLICY,
        "fulfillment": STANDARD_ONLY,
        "variants": [{"id": "V-LP-TB-06-BASE", "config": "32GB/2TB", "stock_qty": 0, "restock_eta": "2026-09-12"}],
    },
    {
        "id": "LP-TB-07",
        "name": "UltraBook Flex 14",
        "description": "Convertible ultrabook balancing portability and everyday performance.",
        "base_price": 47250,
        "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 14.0, "gaming_benchmark_score": 2200},
        "policy": AVERAGE_POLICY,
        "fulfillment": STANDARD_EXPRESS,
        "variants": [{"id": "V-LP-TB-07-BASE", "config": "16GB/512GB", "stock_qty": 9}],
    },
    {
        "id": "LP-TB-08",
        "name": "BudgetBasic 15",
        "description": "Cheapest usable laptop in the catalog; no-frills policy.",
        "base_price": 35499,
        "electronics": {"ram_gb": 8, "storage_gb": 256, "battery_hours": 12.0, "gaming_benchmark_score": 900},
        "policy": {"return_window_days": 7, "refund_type": "partial", "cancellation_allowed": False},
        "fulfillment": STANDARD_ONLY,
        "variants": [{"id": "V-LP-TB-08-BASE", "config": "8GB/256GB", "stock_qty": 25}],
    },
    {
        "id": "LP-TB-09",
        "name": "PowerGamer Pro 16",
        "description": "Esports-grade performance with a fair return window.",
        "base_price": 63200,
        "electronics": {"ram_gb": 16, "storage_gb": 1024, "battery_hours": 5.0, "gaming_benchmark_score": 5500},
        "policy": {"return_window_days": 15, "refund_type": "full", "cancellation_allowed": True},
        "fulfillment": STANDARD_EXPRESS,
        "variants": [{"id": "V-LP-TB-09-BASE", "config": "16GB/1TB", "stock_qty": 3}],
    },
    {
        "id": "LP-TB-10",
        "name": "AllRounder 15",
        "description": "Balanced mainstream laptop for study, work, and light gaming.",
        "base_price": 49800,
        "electronics": {"ram_gb": 16, "storage_gb": 512, "battery_hours": 11.0, "gaming_benchmark_score": 3000},
        "policy": {"return_window_days": 20, "refund_type": "full", "cancellation_allowed": True},
        "fulfillment": STANDARD_EXPRESS,
        "variants": [
            {"id": "V-LP-TB-10-BASE", "config": "16GB/512GB", "stock_qty": 11},
            {"id": "V-LP-TB-10-UP", "config": "24GB/1TB", "price_delta": 2500, "stock_qty": 5},
        ],
    },
]
CATALOG.extend(CROSS_MERCHANT_LAPTOPS)

# Accessories/complements for the Layer 2.5 upsell pass. They are real,
# purchasable products (own policy/fulfillment/variant), tagged with the
# categories they complement.
ACCESSORIES: list[dict[str, Any]] = [
    {
        "id": "AC-TB-SLEEVE",
        "name": "TechBazaar Laptop Sleeve 14",
        "description": "Padded neoprene sleeve sized for 13-14 inch laptops.",
        "category": "accessories",
        "accessory_for_categories": ["laptops"],
        "base_price": 1299,
        "policy": EXCELLENT_POLICY,
        "fulfillment": STANDARD_ONLY,
        "variants": [{"id": "V-AC-TB-SLEEVE", "config": "14-inch", "stock_qty": 40}],
    },
    {
        "id": "AC-TB-MOUSE",
        "name": "TechBazaar Wireless Mouse",
        "description": "Silent-click 2.4GHz wireless mouse with USB receiver.",
        "category": "accessories",
        "accessory_for_categories": ["laptops"],
        "base_price": 1499,
        "policy": AVERAGE_POLICY,
        "fulfillment": STANDARD_ONLY,
        "variants": [{"id": "V-AC-TB-MOUSE", "config": "graphite", "stock_qty": 25}],
    },
    {
        "id": "AC-TB-STAND",
        "name": "TechBazaar Aluminium Laptop Stand",
        "description": "Adjustable aluminium stand; improves ergonomics and cooling.",
        "category": "accessories",
        "accessory_for_categories": ["laptops"],
        "base_price": 1899,
        "policy": AVERAGE_POLICY,
        "fulfillment": STANDARD_ONLY,
        "variants": [{"id": "V-AC-TB-STAND", "config": "silver", "stock_qty": 18}],
    },
]


def seed_rows() -> list[Base]:
    rows: list[Base] = list(_merchant_rows())
    for entry in CATALOG + ACCESSORIES:
        rows.extend(_product(entry, entry.get("merchant_id", TECHBAZAAR)))
    return rows


async def seed(session: AsyncSession) -> None:
    rows = seed_rows()
    # No ORM relationships are declared, so flush order is manual: parents first.
    async with session.begin():
        for model in (MerchantModel, ProductModel, PolicyModel, VariantModel, FulfillmentOptionModel):
            for row in rows:
                if isinstance(row, model):
                    session.add(row)
            await session.flush()
    logger.info(
        "seeded %d product(s) across %d merchant(s)",
        len(CATALOG) + len(ACCESSORIES),
        len(_merchant_rows()),
    )


# --- seeded Growth Console history ------------------------------------------------
# Historical AI-buyer sessions so the console opens with real numbers instead of
# honest zeros. Deliberately NOT called from seed(): conftest runs seed() before
# every test and test_merchant_metrics.py computes exact aggregates from its own
# orders. Plain rows only — audit_trail.log_event would publish to Redis and
# allocate sequences through the live runtime's own session.

_HISTORY_STEPS = (
    "intent_extracted",
    "candidates_filtered",
    "optimizer_scored",
    "upsell_suggested",
    "mandate_verified",
    "policy_check",
    "inventory_reserved",
    "razorpay_order_created",
)

HISTORY: list[dict[str, Any]] = [
    {
        "session": "seed-hist-1",
        "orders": [
            {"product_id": "LP-TB-05", "variant_id": "V-LP-TB-05-BASE", "amount": 44500, "status": "confirmed"},
            {"product_id": "AC-TB-SLEEVE", "variant_id": "V-AC-TB-SLEEVE", "amount": 1299, "status": "confirmed"},
        ],
    },
    {
        "session": "seed-hist-2",
        "orders": [
            {"product_id": "LP-TB-01", "variant_id": "V-LP-TB-01-BASE", "amount": 52990, "status": "confirmed"},
            {"product_id": "AC-TB-MOUSE", "variant_id": "V-AC-TB-MOUSE", "amount": 1499, "status": "confirmed"},
        ],
    },
    {
        "session": "seed-hist-3",
        "orders": [
            {"product_id": "LP-TB-10", "variant_id": "V-LP-TB-10-BASE", "amount": 49800, "status": "confirmed"},
            {"product_id": "AC-TB-STAND", "variant_id": "V-AC-TB-STAND", "amount": 1899, "status": "confirmed"},
        ],
    },
    {
        "session": "seed-hist-4",
        "orders": [{"product_id": "LP-APX-01", "variant_id": "V-LP-APX-01", "amount": 56000, "status": "confirmed"}],
    },
    {
        "session": "seed-hist-5",
        "orders": [{"product_id": "LP-TB-03", "variant_id": "V-LP-TB-03-BASE", "amount": 38999, "status": "confirmed"}],
    },
    {
        "session": "seed-hist-6",
        "orders": [
            {
                "product_id": "LP-TB-02",
                "variant_id": "V-LP-TB-02-BASE",
                "amount": 64990,
                "status": "failed",
                "failure_reason": "seeded: payment failed at gateway",
            }
        ],
    },
]


def _history_audit_detail(step: str, order: OrderModel, searched: int, survivors: int) -> dict:
    if step == "intent_extracted":
        return {"category": "laptops"}
    if step == "candidates_filtered":
        return {"category": "laptops", "searched": searched, "survivors": survivors}
    if step == "optimizer_scored":
        return {"candidates_in": survivors, "survivors": survivors, "top_product_id": order.product_id}
    if step == "upsell_suggested":
        return {"primary_product_id": order.product_id}
    if step == "mandate_verified":
        return {"policy_id": order.policy_id}
    if step == "policy_check":
        return {"authorized": True}
    if step == "inventory_reserved":
        return {"variant_id": order.variant_id}
    if step == "razorpay_order_created":
        return {"razorpay_order_id": order.razorpay_order_id, "receipt": order.id}
    return {}


async def seed_history(session: AsyncSession) -> None:
    """Write the demo's historical sessions: orders plus a matching audit
    timeline (sequence 1..9 per session) and per-session sequence counters,
    so any later real event for these ids continues monotonically."""
    now = datetime.now(UTC)
    searched = len(CATALOG) + len(ACCESSORIES)
    async with session.begin():
        gateway_seq = 0
        for day, entry in enumerate(HISTORY, start=1):
            created = now - timedelta(days=day)
            sid = entry["session"]
            orders: list[OrderModel] = []
            for spec in entry["orders"]:
                gateway_seq += 1
                orders.append(
                    OrderModel(
                        id=f"seed_order_{gateway_seq}",
                        policy_id="seed-policy",
                        variant_id=spec["variant_id"],
                        product_id=spec["product_id"],
                        amount=Decimal(str(spec["amount"])),
                        currency="INR",
                        status=spec["status"],
                        razorpay_order_id=f"order_seed_{gateway_seq}",
                        razorpay_payment_id=f"pay_seed_{gateway_seq}",
                        session_id=sid,
                        failure_reason=spec.get("failure_reason", ""),
                        created_at=created,
                        updated_at=created,
                    )
                )
            primary = orders[0]
            steps: list[tuple[int, str, dict, str]] = [
                (seq, step, _history_audit_detail(step, primary, searched, searched), "ok")
                for seq, step in enumerate(_HISTORY_STEPS, start=1)
            ]
            if primary.status == "failed":
                steps.append(
                    (
                        len(steps) + 1,
                        "payment_failed",
                        {"order_id": primary.id, "reason": primary.failure_reason},
                        "failed",
                    )
                )
            else:
                steps.append(
                    (
                        len(steps) + 1,
                        "order_confirmed",
                        {
                            "order_id": primary.id,
                            "razorpay_order_id": primary.razorpay_order_id,
                            "razorpay_payment_id": primary.razorpay_payment_id,
                            "amount_inr": float(primary.amount),
                        },
                        "ok",
                    )
                )
            for seq, step, detail, status in steps:
                session.add(
                    AuditEventModel(
                        session_id=sid, sequence_number=seq, step=step, detail=detail, status=status
                    )
                )
            session.add(AuditSessionCounterModel(session_id=sid, last_sequence=len(steps)))
            session.add_all(orders)
    logger.info("seeded %d history session(s)", len(HISTORY))

async def main() -> None:
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    async with session_factory() as session:
        await seed(session)
        await seed_history(session)
    await engine.dispose()
    print(
        f"Seeded {len(CATALOG)} laptops and {len(ACCESSORIES)} accessories "
        f"across {len(_merchant_rows())} merchants, plus {len(HISTORY)} "
        f"history sessions for the Growth Console."
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
