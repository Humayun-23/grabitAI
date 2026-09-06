"""Phase 5a & 5b: MCP read-only tools and gated purchase — no network, seeded rows only.

A foreign agent lists laptops, quotes upsell, dry-runs authorization, and
executes gated purchases through `app.services.mcp_purchase` and `mcp_tools`.
Every call audit-logs under its `session_id`; unknown ids are clean `NotFound`
errors with a failed audit row, never a raw 500.
"""

import pathlib
import re
from base64 import b64decode
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from app.main import app
from app.models import VariantModel
from app.models.transaction import AuditEventModel, DelegatedPolicyModel, OrderModel
from app.schemas.transaction import DelegatedPolicy
from app.services import audit_trail, mandate_signing, mcp_purchase, mcp_tools
from app.services.commerce_tools import NotFound


def _make_signed_policy(**overrides) -> DelegatedPolicy:
    defaults = dict(
        id="delegation-mcp-1",
        max_transaction_amount=6000.0,
        allowed_categories=["laptops", "accessories"],
        allowed_merchant_verified_only=True,
        max_transactions=3,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return mandate_signing.self_signed(DelegatedPolicy(**(defaults | overrides)))


async def _insert_policy(session, policy: DelegatedPolicy) -> None:
    session.add(
        DelegatedPolicyModel(
            id=policy.id,
            max_transaction_amount=policy.max_transaction_amount,
            allowed_categories=policy.allowed_categories,
            allowed_merchant_verified_only=policy.allowed_merchant_verified_only,
            max_transactions=policy.max_transactions,
            transactions_used=0,
            expires_at=policy.expires_at,
            public_key=b64decode(policy.public_key) if policy.public_key else None,
            signature=b64decode(policy.signature) if policy.signature else None,
        )
    )
    await session.flush()


async def _steps(db_session, session_id: str) -> list[tuple[str, str]]:
    # own-session audit writes commit on a separate connection: expire the
    # test session's identity map so the SELECT sees them.
    db_session.expire_all()
    rows = (
        await db_session.scalars(
            select(AuditEventModel)
            .where(AuditEventModel.session_id == session_id)
            .order_by(AuditEventModel.sequence_number)
        )
    ).all()
    return [(r.step, r.status) for r in rows]


async def test_search_lists_laptops_and_audits(db_session) -> None:
    products = await mcp_tools.search_products("laptops", session_id="mcp-t1", session=db_session)

    assert len(products) == 13
    assert all(p.category == "laptops" for p in products)
    assert [p.id for p in products][:2] == ["LP-TB-08", "LP-TB-03"]  # cheapest first

    steps = await _steps(db_session, "mcp-t1")
    assert steps == [("mcp_search", "ok")]
    row = (
        await db_session.scalars(
            select(AuditEventModel).where(
                AuditEventModel.session_id == "mcp-t1", AuditEventModel.step == "mcp_search"
            )
        )
    ).one()
    assert row.detail["result_count"] == 13


async def test_detail_stock_total_policies_round_trip(db_session) -> None:
    product = await mcp_tools.get_product_detail("LP-TB-01", session_id="mcp-t2", session=db_session)
    assert product.name and product.base_price == 5299.0

    availability = await mcp_tools.check_stock(
        "V-LP-TB-01-BASE", session_id="mcp-t2", session=db_session
    )
    assert (availability.in_stock, availability.qty) is not None
    assert availability.in_stock is True and availability.qty > 0

    breakdown = await mcp_tools.quote_total(
        "V-LP-TB-01-BASE", "express", session_id="mcp-t2", session=db_session
    )
    assert breakdown == {"subtotal": 5299.0, "fulfillment_cost": 49.0, "total": 5348.0}

    policy = await mcp_tools.get_policies("LP-TB-01", session_id="mcp-t2", session=db_session)
    assert (policy.return_window_days, policy.refund_type) == (30, "full")

    assert await _steps(db_session, "mcp-t2") == [
        ("mcp_product_detail", "ok"),
        ("mcp_stock", "ok"),
        ("mcp_price_total", "ok"),
        ("mcp_policies", "ok"),
    ]


@pytest.mark.parametrize("op", ["detail", "stock", "total", "policies"])
async def test_unknown_ids_are_clean_notfound_with_failed_audit(db_session, op: str) -> None:
    calls = {
        "detail": lambda: mcp_tools.get_product_detail("LP-NOPE", session_id="mcp-miss", session=db_session),
        "stock": lambda: mcp_tools.check_stock("V-GHOST", session_id="mcp-miss", session=db_session),
        "total": lambda: mcp_tools.quote_total(
            "V-LP-TB-01-BASE", "drone", session_id="mcp-miss", session=db_session
        ),
        "policies": lambda: mcp_tools.get_policies("LP-NOPE", session_id="mcp-miss", session=db_session),
    }
    with pytest.raises(NotFound):
        await calls[op]()

    steps = await _steps(db_session, "mcp-miss")
    assert len(steps) == 1
    assert steps[0][1] == "failed"


async def test_suggest_upsell_quotes_deterministic_pitch(db_session) -> None:
    suggestion = await mcp_tools.suggest_upsell_for_product(
        "LP-TB-01", session_id="mcp-t3", session=db_session
    )

    assert suggestion is not None
    assert suggestion.product.id == "AC-TB-SLEEVE"  # cheapest in-stock complement
    assert suggestion.price == 129.0  # from the DB row, never quoted
    assert "Frequently bought with" in suggestion.reason
    assert suggestion.requires_policy_check is True

    # one call, one domain row — no wrapper double-log
    assert await _steps(db_session, "mcp-t3") == [("upsell_suggested", "ok")]


async def test_suggest_unknown_product_misses_clean(db_session) -> None:
    with pytest.raises(NotFound):
        await mcp_tools.suggest_upsell_for_product("LP-NOPE", session_id="mcp-t4", session=db_session)

    assert await _steps(db_session, "mcp-t4") == [("upsell_declined", "ok")]


async def test_evaluate_upsell_worth_and_over_budget(db_session) -> None:
    worth = await mcp_tools.evaluate_upsell_offer(
        "AC-TB-SLEEVE", 5299.0, max_budget=6000.0, session_id="mcp-t5", session=db_session
    )
    assert worth.worth_it is True  # 129 is ~2% of the primary, bundle within budget

    over = await mcp_tools.evaluate_upsell_offer(
        "AC-TB-SLEEVE", 5299.0, max_budget=5300.0, session_id="mcp-t5", session=db_session
    )
    assert over.worth_it is False  # bundle 5428 exceeds the 5300 headroom
    assert over.within_budget is False

    assert await _steps(db_session, "mcp-t5") == [("buyer_verdict", "ok"), ("buyer_verdict", "ok")]


def test_mcp_modules_never_touch_payments() -> None:
    """Hard-rule guard: no Razorpay import in MCP modules (prose may name it)."""
    for module in ("services/mcp_tools.py", "services/mcp_purchase.py", "api/mcp.py"):
        source = (pathlib.Path("app") / module).read_text()
        assert not re.search(r"^\s*(from|import)\s+\S*razorpay", source, re.M), (
            f"{module} must not import razorpay"
        )


def test_mcp_wire_mounted_alongside_rest() -> None:
    """main.py mounts /mcp without touching existing routers."""
    assert any(getattr(r, "path", "") == "/mcp" for r in app.routes)


async def test_mcp_server_lists_all_tools(db_session) -> None:
    """A foreign client sees the full capability set including purchase (no network)."""
    pytest.importorskip("mcp")
    from app.api.mcp import TOOL_NAMES, mcp
    from app.core.db import engine as module_engine

    # the server tools open their own sessions on the module engine, whose
    # pool binds to the first loop that used it: drop stale cross-test
    # connections so checkout rebinds to this test's loop (production runs
    # one loop per worker, so this is test-only hygiene).
    await module_engine.dispose()

    assert mcp is not None
    tools = await mcp.list_tools()
    assert set(TOOL_NAMES) <= {t.name for t in tools}
    assert "purchase" in TOOL_NAMES

    # end to end through the server object: search hits the seeded catalog
    result = await mcp.call_tool("search_products", {"category": "laptops", "session_id": "mcp-server-t1"})
    assert result is not None
    assert await _steps(db_session, "mcp-server-t1") != []


async def test_purchase_preview_dry_runs_only(db_session) -> None:
    """confirm=False previews authorization without reserving or consuming cap."""
    policy = _make_signed_policy(id="pol-preview-1")
    await _insert_policy(db_session, policy)
    await db_session.commit()

    variant = await db_session.get(VariantModel, "V-LP-TB-01-BASE")
    assert variant is not None
    stock_before = variant.stock_qty

    authz = await mcp_purchase.purchase(
        "pol-preview-1",
        "V-LP-TB-01-BASE",
        confirm=False,
        session_id="mcp-prev-1",
        session=db_session,
    )
    assert authz.authorized is True
    assert authz.failed_rule is None
    await db_session.commit()

    # Verify no reservation, no order, no cap consumed
    await db_session.refresh(variant)
    assert variant.stock_qty == stock_before
    orders = (
        await db_session.scalars(
            select(OrderModel).where(OrderModel.session_id == "mcp-prev-1")
        )
    ).all()
    assert len(orders) == 0
    pol_row = await db_session.get(DelegatedPolicyModel, "pol-preview-1")
    assert pol_row is not None and pol_row.transactions_used == 0

    # Audit event is mcp_purchase_preview
    steps = await _steps(db_session, "mcp-prev-1")
    assert steps == [("mcp_purchase_preview", "ok")]

    # Chain verifies
    chain_check = await audit_trail.verify_chain("mcp-prev-1")
    assert chain_check["ok"] is True and chain_check["checked"] == 1


async def test_purchase_cap_blocked_leaves_no_order(db_session) -> None:
    """Cap-blocked purchase leaves stock and order table untouched."""
    policy = _make_signed_policy(id="pol-blocked-1", max_transaction_amount=1000.0)
    await _insert_policy(db_session, policy)
    await db_session.commit()

    variant = await db_session.get(VariantModel, "V-LP-TB-01-BASE")
    assert variant is not None
    stock_before = variant.stock_qty

    result = await mcp_purchase.purchase(
        "pol-blocked-1",
        "V-LP-TB-01-BASE",
        confirm=True,
        session_id="mcp-block-1",
        session=db_session,
    )
    assert result.status == "blocked"
    assert result.authorization.failed_rule == "amount_exceeds_limit"
    await db_session.commit()

    # Stock untouched, no order
    await db_session.refresh(variant)
    assert variant.stock_qty == stock_before
    orders = (
        await db_session.scalars(
            select(OrderModel).where(OrderModel.session_id == "mcp-block-1")
        )
    ).all()
    assert len(orders) == 0
    pol_row = await db_session.get(DelegatedPolicyModel, "pol-blocked-1")
    assert pol_row is not None and pol_row.transactions_used == 0

    # Audit trail has initiation + mandate_verified + blocked policy_check
    steps = await _steps(db_session, "mcp-block-1")
    assert ("mcp_purchase", "ok") in steps
    assert ("policy_check", "blocked") in steps
    assert not any(s[0] == "inventory_reserved" for s in steps)

    chain_check = await audit_trail.verify_chain("mcp-block-1")
    assert chain_check["ok"] is True


async def test_purchase_confirmed_decrements_stock_and_creates_order(
    db_session, fake_create_order
) -> None:
    """confirm=True executes gate: authorizes, reserves stock, creates order."""
    policy = _make_signed_policy(id="pol-confirm-1", max_transaction_amount=6000.0)
    await _insert_policy(db_session, policy)
    await db_session.commit()

    variant = await db_session.get(VariantModel, "V-LP-TB-01-BASE")
    assert variant is not None
    stock_before = variant.stock_qty

    result = await mcp_purchase.purchase(
        "pol-confirm-1",
        "V-LP-TB-01-BASE",
        confirm=True,
        session_id="mcp-conf-1",
        session=db_session,
    )
    assert result.status == "awaiting_payment"
    assert result.order_id and result.razorpay_order_id
    await db_session.commit()

    # Stock decremented, order committed
    await db_session.refresh(variant)
    assert variant.stock_qty == stock_before - 1
    order = (
        await db_session.scalars(
            select(OrderModel).where(OrderModel.session_id == "mcp-conf-1")
        )
    ).one()
    assert order.id == result.order_id
    assert order.variant_id == "V-LP-TB-01-BASE"
    assert order.status == "awaiting_payment"

    pol_row = await db_session.get(DelegatedPolicyModel, "pol-confirm-1")
    assert pol_row is not None and pol_row.transactions_used == 1

    steps = await _steps(db_session, "mcp-conf-1")
    assert steps == [
        ("mcp_purchase", "ok"),
        ("mandate_verified", "ok"),
        ("policy_check", "ok"),
        ("inventory_reserved", "ok"),
        ("razorpay_order_created", "ok"),
    ]

    chain_check = await audit_trail.verify_chain("mcp-conf-1")
    assert chain_check["ok"] is True and chain_check["checked"] == 5


async def test_purchase_unknown_ids_handled_cleanly(db_session) -> None:
    """Unknown variant raises NotFound with audit; unknown policy returns blocked."""
    policy = _make_signed_policy(id="pol-clean-1")
    await _insert_policy(db_session, policy)
    await db_session.commit()

    with pytest.raises(NotFound):
        await mcp_purchase.purchase(
            "pol-clean-1",
            "V-NONEXISTENT",
            confirm=False,
            session_id="mcp-err-1",
            session=db_session,
        )
    await db_session.commit()
    assert await _steps(db_session, "mcp-err-1") == [("mcp_purchase_preview", "failed")]

    res = await mcp_purchase.purchase(
        "pol-ghost",
        "V-LP-TB-01-BASE",
        confirm=True,
        session_id="mcp-err-2",
        session=db_session,
    )
    assert res.status == "blocked"
    assert res.authorization.failed_rule == "unknown_policy"
    await db_session.commit()
    assert await _steps(db_session, "mcp-err-2") == [("mcp_purchase", "blocked")]


async def test_mcp_wire_purchase_tool(db_session, fake_create_order) -> None:
    """MCPServer wire supports purchase with preview and confirm."""
    pytest.importorskip("mcp")
    from app.api.mcp import TOOL_NAMES, mcp
    from app.core.db import engine as module_engine

    await module_engine.dispose()
    assert mcp is not None
    assert "purchase" in TOOL_NAMES

    policy = _make_signed_policy(id="pol-wire-1")
    await _insert_policy(db_session, policy)
    await db_session.commit()

    # Dry-run preview over the wire
    prev = await mcp.call_tool(
        "purchase",
        {
            "policy_id": "pol-wire-1",
            "variant_id": "V-LP-TB-01-BASE",
            "confirm": False,
            "session_id": "mcp-wire-session",
        },
    )
    assert prev is not None

    # Confirmed purchase over the wire
    res = await mcp.call_tool(
        "purchase",
        {
            "policy_id": "pol-wire-1",
            "variant_id": "V-LP-TB-01-BASE",
            "confirm": True,
            "session_id": "mcp-wire-session",
        },
    )
    assert res is not None


async def test_mcp_full_agent_flow_chain_verifies(db_session, fake_create_order) -> None:
    """Full stage beat over a single session: search -> detail -> upsell -> preview -> purchase."""
    sid = "mcp-stage-flow"
    policy = _make_signed_policy(id="pol-stage-1")
    await _insert_policy(db_session, policy)
    await db_session.commit()

    # 1. Search products
    products = await mcp_tools.search_products("laptops", session_id=sid, session=db_session)
    assert len(products) > 0
    chosen = products[0]

    # 2. Get product detail
    detail = await mcp_tools.get_product_detail(chosen.id, session_id=sid, session=db_session)
    assert detail.id == chosen.id

    # 3. Suggest upsell (seller pitch)
    upsell = await mcp_tools.suggest_upsell_for_product(chosen.id, session_id=sid, session=db_session)
    assert upsell is not None

    # 4. Evaluate upsell (buyer verdict)
    verdict = await mcp_tools.evaluate_upsell_offer(
        upsell.product.id, float(detail.base_price), session_id=sid, session=db_session
    )
    assert verdict is not None

    # 5. Dry-run preview
    variant = (
        await db_session.scalars(
            select(VariantModel).where(VariantModel.product_id == chosen.id).order_by(VariantModel.id)
        )
    ).first()
    assert variant is not None
    variant_id = variant.id

    prev = await mcp_purchase.purchase(
        "pol-stage-1", variant_id, confirm=False, session_id=sid, session=db_session
    )
    assert prev.authorized is True
    await db_session.commit()

    # 6. Confirmed purchase
    tx = await mcp_purchase.purchase(
        "pol-stage-1", variant_id, confirm=True, session_id=sid, session=db_session
    )
    assert tx.status == "awaiting_payment"
    await db_session.commit()

    # Entire session hash chain verifies cleanly!
    chain_result = await audit_trail.verify_chain(sid)
    assert chain_result["ok"] is True
    assert chain_result["reason"] == "ok"
    assert chain_result["checked"] >= 8

