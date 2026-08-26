import httpx
import pytest

from app.main import app
from app.schemas.commerce import FulfillmentOption
from app.services.commerce_tools import (
    NotFound,
    calculate_total,
    check_inventory,
    get_fulfillment_options,
    get_policies,
    get_price,
    get_product,
    search_products,
)

# --- search_products -------------------------------------------------------

async def test_search_returns_full_category(db_session) -> None:
    products = await search_products("laptops", session=db_session)
    assert len(products) == 13  # 10 TechBazaar + Apex + QuickDeals + TechBazaar Book B
    assert all(p.category == "laptops" for p in products)


async def test_search_max_price_filters_and_sorts(db_session) -> None:
    products = await search_products("laptops", 50000, session=db_session)
    prices = [p.base_price for p in products]
    assert prices == sorted(prices)
    assert all(price <= 50000 for price in prices)
    assert [p.id for p in products][:2] == ["LP-TB-08", "LP-TB-03"]  # 35499, 38999


async def test_search_empty_result(db_session) -> None:
    assert await search_products("laptops", 1000, session=db_session) == []


# --- get_product -----------------------------------------------------------

async def test_get_product_found(db_session) -> None:
    product = await get_product("LP-TB-01", session=db_session)
    assert product.name == "BatteryMax Pro 14"
    assert product.merchant_id == "m-techbazaar"
    ext = product.electronics()
    assert ext is not None and ext.battery_hours == 18.0


async def test_get_product_not_found(db_session) -> None:
    with pytest.raises(NotFound):
        await get_product("LP-NOPE", session=db_session)


# --- check_inventory ---------------------------------------------------------

async def test_check_inventory_in_stock(db_session) -> None:
    availability = await check_inventory("V-LP-TB-01-BASE", session=db_session)
    assert availability.in_stock is True
    assert availability.qty == 12
    assert availability.restock_eta is None


async def test_check_inventory_out_of_stock(db_session) -> None:
    availability = await check_inventory("V-LP-TB-04-BASE", session=db_session)
    assert availability.in_stock is False
    assert availability.qty == 0
    assert availability.restock_eta == "2026-09-05"


async def test_check_inventory_unknown_variant(db_session) -> None:
    with pytest.raises(NotFound):
        await check_inventory("V-GHOST", session=db_session)


# --- get_price ---------------------------------------------------------------

async def test_get_price_base_variant(db_session) -> None:
    assert await get_price("V-LP-TB-01-BASE", session=db_session) == 52990.0


async def test_get_price_includes_delta(db_session) -> None:
    # 52990 base + 4000 upgrade delta
    assert await get_price("V-LP-TB-01-UP", session=db_session) == 56990.0


# --- get_policies ------------------------------------------------------------

async def test_get_policies_excellent(db_session) -> None:
    policy = await get_policies("LP-TB-01", session=db_session)
    assert (policy.return_window_days, policy.refund_type, policy.cancellation_allowed) == (30, "full", True)


async def test_get_policies_poor(db_session) -> None:
    policy = await get_policies("LP-TB-02", session=db_session)
    assert (policy.return_window_days, policy.refund_type, policy.cancellation_allowed) == (7, "none", False)


async def test_get_policies_missing(db_session) -> None:
    with pytest.raises(NotFound):
        await get_policies("LP-NOPE", session=db_session)


# --- get_fulfillment_options ---------------------------------------------------

async def test_get_fulfillment_options(db_session) -> None:
    result = await get_fulfillment_options("LP-TB-01", session=db_session)
    assert len(result) == 1
    fulfillment = result[0]
    assert fulfillment.product_id == "LP-TB-01"
    methods = {o.method: o for o in fulfillment.options}
    assert set(methods) == {"standard", "express"}
    assert methods["express"].cost == 499.0 and methods["express"].eta_days == 1
    assert methods["standard"].cost == 0.0


# --- calculate_total -------------------------------------------------------------

async def test_calculate_total_by_method_name(db_session) -> None:
    breakdown = await calculate_total("V-LP-TB-01-BASE", "express", session=db_session)
    assert breakdown == {"subtotal": 52990.0, "fulfillment_cost": 499.0, "total": 53489.0}


async def test_calculate_total_free_standard(db_session) -> None:
    breakdown = await calculate_total("V-LP-TB-08-BASE", "standard", session=db_session)
    assert breakdown["total"] == 35499.0 and breakdown["fulfillment_cost"] == 0.0


async def test_calculate_total_with_option_object(db_session) -> None:
    option = FulfillmentOption(method="same-day-courier", eta_days=0.5, cost=850)
    breakdown = await calculate_total("V-LP-TB-08-BASE", option, session=db_session)
    assert breakdown == {"subtotal": 35499.0, "fulfillment_cost": 850.0, "total": 36349.0}


async def test_calculate_total_unknown_method(db_session) -> None:
    with pytest.raises(NotFound):
        await calculate_total("V-LP-TB-08-BASE", "drone", session=db_session)


# --- HTTP surface ------------------------------------------------------------------

async def test_routes_serve_seeded_catalog(db_session) -> None:
    from app.core.db import get_db

    async def override() -> dict:
        yield db_session

    app.dependency_overrides[get_db] = override
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get("/api/commerce/products", params={"category": "laptops"})
            assert resp.status_code == 200
            assert len(resp.json()) == 13

            resp = await client.get("/api/commerce/products/LP-TB-02/policies")
            assert resp.status_code == 200 and resp.json()["refund_type"] == "none"

            resp = await client.get("/api/commerce/variants/V-LP-TB-06-BASE/inventory")
            body = resp.json()
            assert resp.status_code == 200 and body["in_stock"] is False

            resp = await client.post(
                "/api/commerce/calculate-total",
                json={"variant_id": "V-LP-TB-03-UP", "fulfillment_option": "standard"},
            )
            # 38999 + 3500 delta, free standard shipping
            assert resp.status_code == 200 and resp.json()["total"] == 42499.0

            resp = await client.get("/api/commerce/products/GHOST")
            assert resp.status_code == 404
    finally:
        app.dependency_overrides.pop(get_db, None)
