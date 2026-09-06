"""MCP gated purchase: the foreign agent's money path (Phase 5b).

One tool: `purchase(policy_id, variant_id, confirm)` —
- `confirm=False`: dry-run `policy_engine.authorize()` only. No reservation,
  no order, no cap consumed. Audit-logs `mcp_purchase_preview`.
- `confirm=True`: full `transaction_controller.execute()` — authorize,
  reserve, Razorpay order. The gate's own steps (`mandate_verified`,
  `policy_check`, `inventory_reserved`, …) are the timeline, prefixed by one
  `mcp_purchase` initiation event under the caller's `session_id`.

Server-side `ProposedAction`: variant, product, price, category, and merchant
standing are all read from DB rows inside this module — the wire NEVER
supplies price or authority, and there is no lighter-weight path around the
gate (same one the demo uses).

Money boundary: this module calls `transaction_controller`, which owns the
`razorpay_client` edge. It must never import `razorpay_client` directly —
the gate stays the only path to money (asserted in `tests/test_mcp.py`).
"""

import logging
from base64 import b64encode
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import session_factory
from app.models import MerchantModel, ProductModel, VariantModel
from app.models.transaction import DelegatedPolicyModel
from app.schemas.transaction import (
    AuthorizationResult,
    DelegatedPolicy,
    ProposedAction,
    TransactionResult,
)
from app.services import audit_trail, commerce_tools, policy_engine, transaction_controller
from app.services.commerce_tools import NotFound

logger = logging.getLogger("grabitai.mcp_purchase")

__all__ = [
    "NotFound",
    "preview_purchase",
    "execute_purchase",
    "purchase",
]


@asynccontextmanager
async def _session_or(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    if session is not None:
        yield session
    else:
        async with session_factory() as owned:
            yield owned


def _effective_policy(row: DelegatedPolicyModel) -> tuple[DelegatedPolicy, int]:
    """Persisted row -> gate input. Mirrors `_run_gated`'s mapping: the row
    is authoritative (live `transactions_used`, signed mandate material)."""
    return (
        DelegatedPolicy(
            id=row.id,
            max_transaction_amount=float(row.max_transaction_amount),
            allowed_categories=list(row.allowed_categories or []),
            allowed_merchant_verified_only=row.allowed_merchant_verified_only,
            max_transactions=row.max_transactions,
            expires_at=row.expires_at,
            public_key=b64encode(row.public_key).decode() if row.public_key else None,
            signature=b64encode(row.signature).decode() if row.signature else None,
        ),
        row.transactions_used,
    )


async def _build_action(variant_id: str, session: AsyncSession) -> ProposedAction:
    """ProposedAction from DB rows only. Raises NotFound on unknown variant."""
    variant = await session.get(VariantModel, variant_id)
    if variant is None:
        raise NotFound(f"variant {variant_id!r} not found")
    product = await session.get(ProductModel, variant.product_id)
    if product is None:  # pragma: no cover — seed/DB invariant, not a wire case
        raise NotFound(f"product for variant {variant_id!r} not found")
    merchant = await session.get(MerchantModel, product.merchant_id)
    amount = await commerce_tools.get_price(variant_id, session=session)
    return ProposedAction(
        variant_id=variant.id,
        product_id=product.id,
        amount=amount,
        category=product.category,
        merchant_id=product.merchant_id,
        merchant_verified=bool(merchant and merchant.verified),
    )


async def preview_purchase(
    policy_id: str,
    variant_id: str,
    *,
    session_id: str = "default",
    session: AsyncSession | None = None,
) -> AuthorizationResult:
    """Dry-run the gate: authorize without reserving, ordering, or consuming cap."""
    owned = session is None
    async with _session_or(session) as s:
        try:
            action = await _build_action(variant_id, s)
        except NotFound as exc:
            await audit_trail.log_event(
                session_id,
                "mcp_purchase_preview",
                {"policy_id": policy_id, "variant_id": variant_id, "error": str(exc)},
                status="failed",
                message=f"MCP purchase preview for {variant_id!r} missed.",
                db=s,
            )
            if owned:
                await s.commit()
            raise
        row = await s.get(DelegatedPolicyModel, policy_id)
        if row is None:
            authz = AuthorizationResult(
                authorized=False,
                reason=f"No delegated policy {policy_id!r} found; no money moved.",
                failed_rule="unknown_policy",
            )
            await audit_trail.log_event(
                session_id,
                "mcp_purchase_preview",
                {"policy_id": policy_id, "action": action.model_dump(), **authz.detail},
                status="blocked",
                message=authz.reason,
                db=s,
            )
            if owned:
                await s.commit()
            return authz
        policy, used = _effective_policy(row)
        authz = policy_engine.authorize(action, policy, transactions_used=used)
        await audit_trail.log_event(
            session_id,
            "mcp_purchase_preview",
            {
                "policy_id": policy_id,
                "action": action.model_dump(),
                "transactions_used": used,
                **authz.detail,
            },
            status="ok" if authz.authorized else "blocked",
            message=(
                f"MCP preview: {variant_id} at INR {action.amount:,.2f} "
                f"{'passes' if authz.authorized else 'fails (' + (authz.failed_rule or '') + ')'} "
                f"policy {policy_id!r}; nothing reserved."
            ),
            db=s,
        )
        if owned:
            await s.commit()
        return authz


async def purchase(
    policy_id: str,
    variant_id: str,
    confirm: bool = False,
    *,
    session_id: str = "default",
    session: AsyncSession | None = None,
) -> AuthorizationResult | TransactionResult:
    """One tool: dry-run or execute a purchase under a delegated policy.

    - confirm=False: dry-runs policy_engine.authorize() only via preview_purchase().
      No inventory reserved, no order created, no cap consumed.
    - confirm=True: executes the full gate via execute_purchase() — authorize,
      reserve inventory, create Razorpay order.
    """
    if not confirm:
        return await preview_purchase(policy_id, variant_id, session_id=session_id, session=session)
    return await execute_purchase(policy_id, variant_id, session_id=session_id, session=session)


async def execute_purchase(
    policy_id: str,
    variant_id: str,
    *,
    session_id: str = "default",
    session: AsyncSession | None = None,
) -> TransactionResult:
    """Run the full gate: authorize -> reserve -> Razorpay order.

    The initiation event joins the caller's transaction, so the MCP session's
    trace stays fork-free single-context (initiation first, gate steps after).
    Owned sessions commit before returning; caller sessions stay caller-owned.
    """
    owned = session is None
    async with _session_or(session) as s:
        try:
            action = await _build_action(variant_id, s)
        except NotFound as exc:
            await audit_trail.log_event(
                session_id,
                "mcp_purchase",
                {"policy_id": policy_id, "variant_id": variant_id, "error": str(exc)},
                status="failed",
                message=f"MCP purchase for {variant_id!r} missed.",
                db=s,
            )
            if owned:
                await s.commit()
            raise
        row = await s.get(DelegatedPolicyModel, policy_id)
        if row is None:
            authz = AuthorizationResult(
                authorized=False,
                reason=f"No delegated policy {policy_id!r} found; no money moved.",
                failed_rule="unknown_policy",
            )
            await audit_trail.log_event(
                session_id,
                "mcp_purchase",
                {"policy_id": policy_id, "action": action.model_dump(), **authz.detail},
                status="blocked",
                message=authz.reason,
                db=s,
            )
            if owned:
                await s.commit()
            return TransactionResult(status="blocked", authorization=authz, message=authz.reason)
        policy, _ = _effective_policy(row)
        await audit_trail.log_event(
            session_id,
            "mcp_purchase",
            {"policy_id": policy_id, "action": action.model_dump()},
            message=(
                f"Foreign agent purchases {variant_id} at INR {action.amount:,.2f} "
                f"under policy {policy_id!r}; running the gate."
            ),
            db=s,
        )
        result = await transaction_controller.execute(action, policy, session=s, session_id=session_id)
        if owned:
            await s.commit()
        return result
