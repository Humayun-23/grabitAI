"""Catalog normalization: messy merchant listings -> clean Product schema.

Provenance policy:
- Values taken verbatim or mechanically parsed from merchant data (unit strings,
  price formats) are "merchant".
- Semantic guesses by us (category classification from free text, generated
  descriptions, default fills, absent collections) are "ai_inferred" and logged.
"""

import logging
import re
from typing import Any

from app.schemas.commerce import ElectronicsExtension, Product

logger = logging.getLogger("grabitai.catalog")

# Typical ultrabook battery used when a listing gives no battery information.
TYPICAL_BATTERY_HOURS = 8.0

ID_KEYS = ("id", "product_id", "sku", "listing_id")
MERCHANT_KEYS = ("merchant_id", "seller_id", "vendor_id", "merchant", "seller", "vendor")
NAME_KEYS = ("name", "title", "product_name", "item_name", "item")
PRICE_KEYS = ("price", "base_price", "cost", "amount", "mrp")
CURRENCY_KEYS = ("currency", "currency_code")
DESC_KEYS = ("description", "desc", "details", "specs", "summary")
CATEGORY_KEYS = ("category", "type", "department", "product_type")
IMAGE_LIST_KEYS = ("images", "image_urls", "photos", "pictures", "gallery")
IMAGE_SINGLE_KEYS = ("image", "image_url", "img", "photo", "thumbnail")
RAM_KEYS = ("ram", "ram_gb", "memory", "installed_ram")
STORAGE_KEYS = ("storage", "storage_gb", "ssd", "hdd", "rom", "disk", "drive")
BATTERY_KEYS = ("battery", "battery_life", "battery_hours", "battery_backup")
GAMING_KEYS = ("gaming_benchmark_score", "gaming_benchmark", "graphics_benchmark", "gaming_score", "benchmark")

_CATEGORY_KEYWORDS: list[tuple[tuple[str, ...], str]] = [
    (("laptop", "notebook", "macbook", "ultrabook", "thinkpad"), "laptops"),
    (("phone", "smartphone", "iphone", "android"), "phones"),
    (("headphone", "earbud", "earphone"), "audio"),
    (("tablet", "ipad"), "tablets"),
    (("camera",), "cameras"),
    (("watch", "wearable"), "wearables"),
]

_CURRENCY_SYMBOLS: list[tuple[str, str]] = [
    ("₹", "INR"),
    ("rs.", "INR"),
    ("rs ", "INR"),
    ("inr", "INR"),
    ("$", "USD"),
    ("usd", "USD"),
    ("€", "EUR"),
]

_MONEY_STRIP_RE = re.compile(r"[₹$€,]|rs\.?|inr|usd", re.IGNORECASE)
_RAM_TEXT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*gb\s*(?:ram|memory)", re.IGNORECASE)
_STORAGE_UNITED_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(tb|gb)\b", re.IGNORECASE)
_BATTERY_TEXT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:hours?|hrs?|h)\b", re.IGNORECASE)
_NUMBER_RE = re.compile(r"^\d+(?:\.\d+)?$")


class NormalizationError(ValueError):
    """Raised when a raw listing cannot be normalized (missing required data)."""


def _pick(raw: dict[str, Any], *keys: str) -> Any:
    for key in keys:
        value = raw.get(key)
        if value is not None and value != "":
            return value
    return None


def _parse_number(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return float(value)
    if isinstance(value, str):
        cleaned = _MONEY_STRIP_RE.sub("", value).strip()
        if _NUMBER_RE.match(cleaned):
            return float(cleaned)
    return None


def _detect_currency(raw: dict[str, Any]) -> tuple[str, bool]:
    """Returns (currency, inferred). Explicit field wins; then symbol sniffing."""
    explicit = _pick(raw, *CURRENCY_KEYS)
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().upper(), False
    haystack = " ".join(str(v) for v in raw.values() if isinstance(v, str)).lower()
    for token, currency in _CURRENCY_SYMBOLS:
        if token in haystack:
            return currency, False
    return "INR", True


def _classify_category(text: str) -> str:
    lowered = text.lower()
    for keywords, category in _CATEGORY_KEYWORDS:
        if any(k in lowered for k in keywords):
            return category
    return "uncategorized"


def _parse_size_gb(value: Any) -> int | None:
    """RAM/storage sizes tolerate: 16, "16", "16GB", "16 GB RAM", "1TB HDD", "512 gb ssd nvme"."""
    number = _parse_number(value)
    if number is not None:
        return round(number)
    if not isinstance(value, str):
        return None
    match = _STORAGE_UNITED_RE.search(value)
    if not match:
        return None
    amount, unit = float(match.group(1)), match.group(2).lower()
    return round(amount * 1024) if unit == "tb" else round(amount)


def _parse_ram_gb(raw: dict[str, Any], text_fallback: str) -> tuple[int | None, bool]:
    value = _pick(raw, *RAM_KEYS)
    if value is not None:
        size = _parse_size_gb(value)
        if size is not None:
            return size, False
    if value is None:
        match = _RAM_TEXT_RE.search(text_fallback)
        if match:
            return round(float(match.group(1))), False
    return None, True


def _parse_storage_gb(raw: dict[str, Any], text_fallback: str) -> tuple[int | None, bool]:
    value = _pick(raw, *STORAGE_KEYS)
    if value is not None:
        size = _parse_size_gb(value)
        if size is not None:
            return size, False
    if value is None:
        match = re.search(r"(\d+(?:\.\d+)?)\s*(tb|gb)\s*(storage|ssd|hdd|disk)", text_fallback, re.IGNORECASE)
        if match:
            amount, unit = float(match.group(1)), match.group(2).lower()
            return (round(amount * 1024) if unit == "tb" else round(amount)), False
    return None, True


def _parse_battery_hours(raw: dict[str, Any], text_fallback: str) -> tuple[float | None, bool]:
    value = _pick(raw, *BATTERY_KEYS)
    if value is not None:
        number = _parse_number(value)
        if number is not None:
            return number, False
        if isinstance(value, str):
            match = _BATTERY_TEXT_RE.search(value)
            if match:
                return float(match.group(1)), False
    match = _BATTERY_TEXT_RE.search(text_fallback)
    if match:
        return float(match.group(1)), False
    return TYPICAL_BATTERY_HOURS, True


def _parse_gaming_score(raw: dict[str, Any]) -> tuple[float | None, bool]:
    value = _pick(raw, *GAMING_KEYS)
    score = _parse_number(value) if value is not None else None
    return (score, score is None)


def normalize_product(raw: dict[str, Any]) -> Product:
    product_id = _pick(raw, *ID_KEYS)
    merchant_id = _pick(raw, *MERCHANT_KEYS)
    name = _pick(raw, *NAME_KEYS)
    base_price = _pick(raw, *PRICE_KEYS)

    required_values = (
        ("id", product_id),
        ("merchant_id", merchant_id),
        ("name", name),
        ("base_price", base_price),
    )
    missing = [
        field
        for field, value in required_values
        if value is None or (isinstance(value, str) and not value.strip())
    ]
    price_value = _parse_number(base_price) if base_price is not None else None
    if price_value is None and "base_price" not in missing:
        missing.append("base_price (unparseable)")
    if missing:
        raise NormalizationError(f"missing required field(s): {', '.join(missing)}")

    assert isinstance(product_id, str) and isinstance(merchant_id, str) and isinstance(name, str)

    currency, currency_inferred = _detect_currency(raw)

    description = _pick(raw, *DESC_KEYS)
    description_inferred = description is None
    if description_inferred:
        description = f"{name}. No description provided by merchant."

    explicit_category = _pick(raw, *CATEGORY_KEYS)
    if isinstance(explicit_category, str) and explicit_category.strip():
        category, category_inferred = explicit_category.strip().lower(), False
    else:
        category, category_inferred = _classify_category(f"{name} {description}"), True

    images_list = _pick(raw, *IMAGE_LIST_KEYS)
    images_single = _pick(raw, *IMAGE_SINGLE_KEYS)
    if isinstance(images_list, list):
        images = [str(i) for i in images_list]
    elif isinstance(images_single, str):
        images = [images_single]
    else:
        images = []
    images_inferred = not images

    text_fallback = " ".join(
        str(v) for k, v in raw.items() if isinstance(v, str) and k in set(DESC_KEYS) | set(NAME_KEYS)
    )
    ram_gb, ram_inferred = _parse_ram_gb(raw, text_fallback)
    storage_gb, storage_inferred = _parse_storage_gb(raw, text_fallback)
    battery_hours, battery_defaulted = _parse_battery_hours(raw, text_fallback)
    gaming_score, gaming_inferred = _parse_gaming_score(raw)

    extension: dict[str, Any] | None = None
    inferred_paths: list[str] = []
    if category == "laptops" or any(not flag for flag in (ram_inferred, storage_inferred)):
        ext = ElectronicsExtension(
            ram_gb=ram_gb, storage_gb=storage_gb, battery_hours=battery_hours, gaming_benchmark_score=gaming_score
        )
        extension = {"electronics": ext}
        prefix = "extensions.electronics"
        if ram_inferred:
            inferred_paths.append(f"{prefix}.ram_gb")
        if storage_inferred:
            inferred_paths.append(f"{prefix}.storage_gb")
        if battery_defaulted:
            inferred_paths.append(f"{prefix}.battery_hours")
        if gaming_inferred:
            inferred_paths.append(f"{prefix}.gaming_benchmark_score")
    if currency_inferred:
        inferred_paths.append("currency")
    if category_inferred:
        inferred_paths.append("category")
    if description_inferred:
        inferred_paths.append("description")
    if images_inferred:
        inferred_paths.append("images")

    product = Product(
        id=product_id.strip(),
        merchant_id=merchant_id.strip(),
        name=name.strip(),
        description=description.strip(),
        category=category,
        base_price=price_value,
        currency=currency,
        images=images,
        extensions=extension or {},
    )
    if inferred_paths:
        product.mark_inferred(*inferred_paths)

    logger.info(
        "normalized %s: %d field(s) ai_inferred %s",
        product.id,
        len(inferred_paths),
        inferred_paths or "(none)",
    )
    logger.debug(
        "normalized %s field origins: %s",
        product.id,
        {path: product.origin_of(path) for path in ("name", "base_price", "currency", "category", "description")},
    )
    return product


def normalize_catalog(raw: list[dict[str, Any]]) -> list[Product]:
    products: list[Product] = []
    for index, entry in enumerate(raw):
        try:
            products.append(normalize_product(entry))
        except NormalizationError as exc:
            raise NormalizationError(f"catalog entry[{index}]: {exc}") from exc
    total_inferred = sum(len(p.inferred_fields) for p in products)
    logger.info(
        "catalog normalized: %d/%d products ok, %d ai_inferred field(s) total",
        len(products),
        len(raw),
        total_inferred,
    )
    return products
