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
    reason_source: str = "template"


class BuyerVerdict(BaseModel):
    """The buyer agent's independent review of the seller's offer.

    Advisory only — it never authorizes money. `worth_it` is pure arithmetic
    over the buyer intent (budget headroom), the delegated cap, and the
    price ratio; `rationale` is the human-facing sentence. The human decides
    via `accept_upsell`; the gate still re-checks everything on execution.
    """

    worth_it: bool
    rationale: str
    price_ratio: float = Field(ge=0)
    within_budget: bool = True
    within_cap: bool = True
    source: str = "deterministic"
