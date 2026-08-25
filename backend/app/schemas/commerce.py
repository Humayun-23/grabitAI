"""Agent Commerce Schema — universal, domain-agnostic commerce entities.

Provenance model: enrichable fields carry their origin in the owning entity's
`provenance` map (field path -> "merchant" | "ai_inferred"). Absence from the
map means merchant-provided. Nested extension fields use dotted paths, e.g.
"extensions.electronics.battery_hours". AI-inferred data must never silently
become a trusted business fact (PROJECT_CONTEXT.md §5).
"""

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

Provenance = Literal["merchant", "ai_inferred"]
RefundType = Literal["full", "partial", "none"]

DEFAULT_PROVENANCE: Provenance = "merchant"


class ProvenanceTracker(BaseModel):
    """Mixin giving entities a field-path -> origin map."""

    provenance: dict[str, Provenance] = {}

    def mark_inferred(self, *field_paths: str) -> None:
        for path in field_paths:
            self.provenance[path] = "ai_inferred"

    def origin_of(self, field_path: str) -> Provenance:
        return self.provenance.get(field_path, DEFAULT_PROVENANCE)

    @property
    def inferred_fields(self) -> list[str]:
        return sorted(p for p, o in self.provenance.items() if o == "ai_inferred")


class Merchant(ProvenanceTracker):
    id: str
    name: str
    verified: bool = False
    reliability_score: float = Field(default=0.5, ge=0, le=1)
    return_policy_summary: str = ""
    avg_fulfillment_days: int | None = None


class ElectronicsExtension(BaseModel):
    ram_gb: int | None = None
    storage_gb: int | None = None
    battery_hours: float | None = None
    gaming_benchmark_score: float | None = None


class Variant(BaseModel):
    id: str
    product_id: str
    attributes: dict[str, Any] = {}
    price_delta: float = 0.0
    stock_qty: int = 0


class Availability(BaseModel):
    variant_id: str
    in_stock: bool
    qty: int = 0
    restock_eta: str | None = None


class Policy(BaseModel):
    product_id: str
    return_window_days: int = 0
    refund_type: RefundType = "none"
    cancellation_allowed: bool = False


class FulfillmentOption(BaseModel):
    method: str
    eta_days: float
    cost: float = 0.0


class Fulfillment(BaseModel):
    product_id: str
    options: list[FulfillmentOption] = []


class Product(ProvenanceTracker):
    id: str
    merchant_id: str
    name: str
    description: str = ""
    category: str
    base_price: float = Field(ge=0)
    currency: str = "INR"
    images: list[str] = []
    extensions: dict[str, Any] = {}
    # Categories this product is an accessory/complement FOR, e.g. a laptop
    # sleeve carries ["laptops"]. Empty for ordinary products.
    accessory_for_categories: list[str] = []

    @model_validator(mode="after")
    def _coerce_electronics_extension(self) -> "Product":
        ext = self.extensions.get("electronics")
        if isinstance(ext, dict):
            self.extensions["electronics"] = ElectronicsExtension.model_validate(ext)
        elif not isinstance(ext, ElectronicsExtension | None):
            raise ValueError("extensions['electronics'] must be an object or ElectronicsExtension")
        return self

    def electronics(self) -> ElectronicsExtension | None:
        ext = self.extensions.get("electronics")
        return ext if isinstance(ext, ElectronicsExtension) else None
