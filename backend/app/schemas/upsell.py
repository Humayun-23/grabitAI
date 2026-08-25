"""Upsell output schema: an explicit, user-facing accessory offer."""

from pydantic import BaseModel, Field

from app.schemas.commerce import Product


class UpsellSuggestion(BaseModel):
    """A complement offered AFTER the primary pick, never auto-added.

    The frontend surfaces this object with accept/decline actions; it joins
    the order only on explicit acceptance. `requires_policy_check` is
    deliberately a hard flag: when the transaction controller runs, the
    accepted upsell is treated as its own line item subject to the SAME
    bounded/gated policy check as the primary purchase -- there is no
    lighter-weight path for upsells.
    """

    product: Product
    reason: str
    price: float = Field(ge=0)
    requires_policy_check: bool = True
