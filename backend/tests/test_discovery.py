"""Agent-discovery manifest: /.well-known/ai-commerce.json exposes the live
catalog, mandate policy schema, and payment capabilities to external AI buyers."""


async def test_manifest_exposes_protocol_payments_and_mandate(api_client) -> None:
    response = await api_client.get("/.well-known/ai-commerce.json")
    assert response.status_code == 200
    body = response.json()

    assert body["payments"]["provider"] == "razorpay"
    assert body["payments"]["mode"] == "test"
    assert "max_transaction_amount" in body["mandate_policy_schema"]
    assert body["protocol"]["mandate_analog"] == "AP2 Intent-Mandate"


async def test_manifest_catalog_projects_seeded_products_and_merchants(api_client) -> None:
    response = await api_client.get("/.well-known/ai-commerce.json")
    assert response.status_code == 200
    body = response.json()

    laptops = [p for p in body["catalog"]["products"] if p["category"] == "laptops"]
    assert body["catalog"]["categories"]["laptops"]["count"] >= 10
    assert len(laptops) >= 12  # 10 TechBazaar + Apex + QuickDeals + TechBazaar Book B
    apex = next(p for p in laptops if p["id"] == "LP-APX-01")
    assert apex["merchant"]["reliability_score"] == 0.95
    assert any(p["merchant"]["verified"] is True for p in body["catalog"]["products"])
