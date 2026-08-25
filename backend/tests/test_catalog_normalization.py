import json
import logging
from pathlib import Path

import pytest

from app.schemas.commerce import ElectronicsExtension, Merchant, Policy, Product
from app.services.catalog_normalization import NormalizationError, normalize_catalog, normalize_product

FIXTURE = Path(__file__).parent / "fixtures" / "laptops_raw.json"


@pytest.fixture
def raw_catalog() -> list[dict]:
    return json.loads(FIXTURE.read_text())


def test_complete_input_is_merchant_provenance(raw_catalog: list[dict]) -> None:
    products = {p.id: p for p in normalize_catalog(raw_catalog)}
    complete = products["LP-001"]

    assert complete.merchant_id == "m-techzone"
    assert complete.base_price == 52999.0
    assert complete.currency == "INR"
    assert complete.category == "laptops"
    assert len(complete.images) == 2
    assert complete.inferred_fields == []
    ext = complete.electronics()
    assert isinstance(ext, ElectronicsExtension)
    assert (ext.ram_gb, ext.storage_gb, ext.battery_hours, ext.gaming_benchmark_score) == (16, 512, 11.0, 3200.0)
    for path in ("name", "base_price", "currency", "category", "description", "extensions.electronics.ram_gb"):
        assert complete.origin_of(path) == "merchant", path


def test_missing_optional_fields_are_inferred_and_logged(
    raw_catalog: list[dict], caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO, logger="grabitai.catalog"):
        products = {p.id: p for p in normalize_catalog(raw_catalog)}

    sparse = products["LP-002"]
    assert sparse.base_price == 57990.0  # parsed from "₹57,990"
    assert sparse.currency == "INR" and sparse.origin_of("currency") == "merchant"  # sniffed from ₹ symbol
    assert sparse.category == "laptops" and sparse.origin_of("category") == "ai_inferred"  # classified from text
    assert sparse.images == [] and sparse.origin_of("images") == "ai_inferred"

    # LP-002 has "details", so its description is merchant-provided
    assert sparse.description == "Lightweight ultrabook for students"
    assert sparse.origin_of("description") == "merchant"

    # LP-005 has no description-like key -> generated placeholder
    bare = products["LP-005"]
    assert "No description provided by merchant." in bare.description
    assert bare.origin_of("description") == "ai_inferred"

    ext = sparse.electronics()
    assert ext is not None
    assert ext.battery_hours == 8.0 and sparse.origin_of("extensions.electronics.battery_hours") == "ai_inferred"
    assert ext.ram_gb is None and sparse.origin_of("extensions.electronics.ram_gb") == "ai_inferred"

    logged = "\n".join(r.message for r in caplog.records)
    assert "LP-002" in logged
    assert "extensions.electronics.battery_hours" in logged
    assert "category" in logged


def test_missing_required_fields_raise() -> None:
    base = {"id": "X1", "merchant_id": "m1", "name": "Laptop", "price": 100}

    with pytest.raises(NormalizationError, match="name"):
        normalize_product({k: v for k, v in base.items() if k != "name"})
    with pytest.raises(NormalizationError, match="base_price"):
        normalize_product({k: v for k, v in base.items() if k != "price"})
    with pytest.raises(NormalizationError, match="id"):
        normalize_product({k: v for k, v in base.items() if k != "id"})
    with pytest.raises(NormalizationError, match="unparseable"):
        normalize_product(base | {"price": "free"})
    # entry index is surfaced by the catalog wrapper
    with pytest.raises(NormalizationError, match=r"entry\[2\].*name"):
        normalize_catalog([base, base | {"id": "X2"}, {"merchant_id": "m1", "price": 5}])


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ({"ram": "16GB"}, 16),
        ({"ram": 16}, 16),
        ({"ram": "16 GB RAM"}, 16),
        ({"specs": "comes with 8 GB RAM installed"}, 8),
        ({"memory": "16 gb ram"}, 16),
    ],
)
def test_ram_unit_variants(raw: dict, expected: int) -> None:
    listing = raw | {"id": "U1", "merchant_id": "m1", "name": "Unit Test Laptop", "price": 100}
    product = normalize_product(listing)
    ext = product.electronics()
    assert ext is not None
    assert ext.ram_gb == expected
    # unit parsing is mechanical, whether from a dedicated key or prose:
    # both stay merchant-provenance
    assert product.origin_of("extensions.electronics.ram_gb") == "merchant"


def test_mixed_formats_across_full_listing(raw_catalog: list[dict]) -> None:
    products = {p.id: p for p in normalize_catalog(raw_catalog)}

    tb_storage = products["LP-003"].electronics()
    assert tb_storage is not None
    assert tb_storage.storage_gb == 1024  # "1TB HDD"

    from_text = products["LP-004"].electronics()
    assert from_text is not None
    assert (from_text.ram_gb, from_text.storage_gb, from_text.battery_hours) == (8, 256, 9.0)

    decimal = products["LP-006"]
    assert decimal.base_price == 61499.50  # "61,499.50 INR"
    assert decimal.currency == "INR" and decimal.origin_of("currency") == "merchant"
    assert decimal.images == ["workpro.png"] and decimal.origin_of("images") == "merchant"

    usd = products["LP-007"]
    assert usd.base_price == 649.99 and usd.currency == "USD"

    defaulted = products["LP-010"]
    assert defaulted.base_price == 89000.0
    assert defaulted.category == "laptops" and defaulted.origin_of("category") == "ai_inferred"


def test_schema_constraints() -> None:
    # reliability_score is bounded to [0, 1] on Merchant
    with pytest.raises(ValueError, match="reliability_score"):
        Merchant(id="m1", name="M", reliability_score=1.5)

    # provenance values are a closed literal set
    with pytest.raises(ValueError, match="provenance"):
        Product.model_validate(
            {
                "id": "P1",
                "merchant_id": "m1",
                "name": "N",
                "category": "laptops",
                "base_price": 1,
                "provenance": {"name": "alien_origin"},
            }
        )
    policy = Policy(product_id="P1", return_window_days=7, refund_type="full", cancellation_allowed=True)
    assert policy.refund_type == "full"
    with pytest.raises(ValueError):
        Policy.model_validate({"product_id": "P1", "refund_type": "store_credit"})
