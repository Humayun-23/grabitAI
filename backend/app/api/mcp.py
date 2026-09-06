"""MCP server: foreign-agent read-only tools (Phase 5a).

Importable WITHOUT the `mcp` SDK installed: `mcp` degrades to None and the
plain tool functions stay usable, so unit tests never need the wire. With
the SDK present, `sse_app()` returns the Starlette sub-app `main.py` mounts
at `/mcp` — existing routers untouched.

Tool handlers take only JSON-serializable args (no sessions): each call
opens its own session through the service layer and audit-logs under the
caller's `session_id`.
"""

import logging
from typing import Any

from app.services import mcp_purchase, mcp_tools

logger = logging.getLogger("grabitai.mcp")

try:  # official SDK, pinned in requirements.txt (mcp==2.1.1, MCPServer API)
    from mcp.server import MCPServer
except ImportError:  # pragma: no cover — SDK missing, wire disabled
    MCPServer = None  # type: ignore[assignment,misc]

TOOL_NAMES = (
    "search_products",
    "get_product_detail",
    "check_stock",
    "quote_total",
    "get_policies",
    "suggest_upsell",
    "evaluate_upsell",
    "purchase",
)


async def search_products(
    category: str, max_price: float | None = None, session_id: str = "default"
) -> list[dict[str, Any]]:
    """List products in a category, optionally price-capped, cheapest first."""
    products = await mcp_tools.search_products(category, max_price, session_id=session_id)
    return [p.model_dump() for p in products]


async def get_product_detail(product_id: str, session_id: str = "default") -> dict[str, Any]:
    """One product's catalog detail (price from the DB row, never quoted)."""
    return (await mcp_tools.get_product_detail(product_id, session_id=session_id)).model_dump()


async def check_stock(variant_id: str, session_id: str = "default") -> dict[str, Any]:
    """Live availability for one purchasable variant."""
    return (await mcp_tools.check_stock(variant_id, session_id=session_id)).model_dump()


async def quote_total(
    variant_id: str, fulfillment_option: str, session_id: str = "default"
) -> dict[str, float]:
    """Subtotal + fulfillment cost for one variant and method name."""
    return await mcp_tools.quote_total(
        variant_id, fulfillment_option, session_id=session_id
    )


async def get_policies(product_id: str, session_id: str = "default") -> dict[str, Any]:
    """Return / refund / cancellation terms for one product."""
    return (await mcp_tools.get_policies(product_id, session_id=session_id)).model_dump()


async def suggest_upsell(product_id: str, session_id: str = "default") -> dict[str, Any] | None:
    """Seller pitch for the product's best in-stock complement (deterministic)."""
    suggestion = await mcp_tools.suggest_upsell_for_product(product_id, session_id=session_id)
    return suggestion.model_dump() if suggestion is not None else None


async def evaluate_upsell(
    accessory_product_id: str,
    primary_price: float,
    max_budget: float | None = None,
    session_id: str = "default",
) -> dict[str, Any]:
    """Advisory buyer verdict on one accessory (pure arithmetic, never gated)."""
    verdict = await mcp_tools.evaluate_upsell_offer(
        accessory_product_id, primary_price, max_budget=max_budget, session_id=session_id
    )
    return verdict.model_dump()


async def purchase(
    policy_id: str,
    variant_id: str,
    confirm: bool = False,
    session_id: str = "default",
) -> dict[str, Any]:
    """Gated purchase through policy_engine -> transaction_controller.

    confirm=False dry-runs authorization only (no reservation, no money moved).
    confirm=True executes the full gate: authorize, reserve inventory, create Razorpay order.
    Price and merchant details are read strictly from DB rows, never from caller args.
    """
    result = await mcp_purchase.purchase(
        policy_id, variant_id, confirm=confirm, session_id=session_id
    )
    return result.model_dump()


_PLAIN_TOOLS = (
    search_products,
    get_product_detail,
    check_stock,
    quote_total,
    get_policies,
    suggest_upsell,
    evaluate_upsell,
    purchase,
)

mcp = None
if MCPServer is not None:  # pragma: no branch — exercised when SDK installed
    mcp = MCPServer("grabitAI")
    for _fn in _PLAIN_TOOLS:
        mcp.tool()(_fn)


def sse_app():  # type: ignore[no-untyped-def]
    """Starlette sub-app for `main.py` to mount at `/mcp`; None without the SDK."""
    if mcp is None:
        logger.warning("mcp SDK missing: /mcp wire disabled, service functions still usable")
        return None
    return mcp.sse_app()
