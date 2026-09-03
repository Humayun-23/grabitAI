"""Layer 2.5 revenue-growth upsell pass: seller proposes, buyer reviews, human decides.

After the optimizer selects the primary product, this pass runs a three-party
negotiation over one accessory/cross-sell candidate:

1. Seller agent (`suggest_upsell`): the merchant side. Candidates always come
   from a deterministic DB lookup (complements tagged via
   `Product.accessory_for_categories`, in-stock, cheapest first). With an LLM
   client, the seller LLM picks among THOSE candidates and writes the pitch;
   its choice is validated against the candidate ids (unknown id -> fallback)
   and the price always comes from the DB row, never the LLM.
2. Buyer agent (`review_upsell`): the buyer's independent judgment. With an
   LLM client, the buyer LLM returns `worth_it` + rationale; hard guards
   (budget headroom, delegated cap/category) still veto, and any LLM failure
   falls back to the deterministic verdict. Advisory only — it never
   authorizes money; the rationale is the human-facing verdict.
3. Human: decides via `accept_upsell`. An accepted offer still runs through
   the SAME bounded/gated transaction check as the primary purchase.

Contract (PROJECT_CONTEXT.md Section 2.5):
- The upsell is OFFERED, never auto-added: the return value is a standalone
  UpsellSuggestion the frontend displays with accept/decline actions; it joins
  the order only on explicit acceptance.
- The accepted upsell goes through the SAME bounded/gated transaction check as
  the primary purchase -- `requires_policy_check` is hard-coded True and there
  is deliberately no lighter-weight path.
- Deterministic base: among in-stock complements, cheapest first, id as
  tiebreak. No complement in stock -> None.
"""

import json
import logging
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import ProductModel, VariantModel
from app.schemas.commerce import Product
from app.schemas.upsell import BuyerVerdict, UpsellSuggestion
from app.services import audit_trail
from app.services.taxonomy import normalize_category

logger = logging.getLogger("grabitai.upsell")

WORTH_PRICE_RATIO = 0.25

SELLER_PROMPT = """You are the merchant's seller agent. Pick the ONE accessory that best
serves the buyer's stated intent from the candidate list, and write a one-sentence pitch.

Return ONLY valid JSON — no markdown fences, no preamble — exactly matching this schema:
{"product_id": string, "reason": string}

Rules:
- "product_id" MUST be one of the candidate ids. Never invent a product.
- "reason" is a one-sentence pitch tying the accessory to the buyer's use case and price math.
- Price and stock come from the catalog, not from you — never quote a price."""

BUYER_PROMPT = """You are the buyer's agent. Judge whether the seller's accessory offer
is worth it for the buyer's stated intent and budget.

Return ONLY valid JSON — no markdown fences, no preamble — exactly matching this schema:
{"worth_it": boolean, "rationale": string}

Rules:
- Weigh use-case fit against the price ratio (accessory vs primary).
- "rationale" is one or two sentences the human reads before deciding.
- You are advisory: the human decides, and hard budget/cap guards still apply."""


class LLMNegotiationError(RuntimeError):
    """Seller/buyer LLM output could not be used (failure or guard rejection)."""


def resolve_llm_client() -> Any | None:
    """Real Anthropic client when configured, else None (deterministic path)."""
    settings = get_settings()
    if not settings.anthropic_api_key:
        return None
    try:
        from anthropic import AsyncAnthropic  # lazy: only needed for LLM negotiation
    except ImportError:
        logger.warning("anthropic package missing; upsell negotiation stays deterministic")
        return None
    if settings.anthropic_base_url:
        return AsyncAnthropic(
            api_key=settings.anthropic_api_key, base_url=settings.anthropic_base_url
        )
    return AsyncAnthropic(api_key=settings.anthropic_api_key)


def _parse_llm_json(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        lines = lines[1:]
        if lines and lines[-1].strip().startswith("```"):
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    data = json.loads(cleaned)
    if not isinstance(data, dict):
        raise LLMNegotiationError("LLM negotiation output must be a JSON object")
    return data


def _llm_text(response: Any) -> str:
    return "".join(
        block.text for block in getattr(response, "content", []) if getattr(block, "type", "") == "text"
    )


@asynccontextmanager
async def _session_or(session: AsyncSession | None) -> AsyncIterator[AsyncSession]:
    """Reuse the caller's session or own one for the call's duration."""
    if session is not None:
        yield session
        return
    from app.core.db import session_factory

    async with session_factory() as owned:
        yield owned


async def _seller_choose_llm(
    candidates: list[dict[str, Any]],
    *,
    selected: Product,
    intent: Any | None,
    primary_price: float | None,
    client: Any,
) -> dict[str, Any]:
    """Seller LLM: pick one candidate id + pitch. Validated by the caller."""
    settings = get_settings()
    intent_summary = {
        "category": getattr(intent, "category", ""),
        "hard_constraints": getattr(intent, "hard_constraints", {}),
        "soft_preferences": getattr(intent, "soft_preferences", {}),
        "raw_message": getattr(intent, "raw_message", ""),
    }
    user_content = json.dumps(
        {
            "selected_product": {"id": selected.id, "name": selected.name},
            "primary_price": primary_price,
            "intent": intent_summary,
            "candidates": candidates,
        }
    )
    response = await client.messages.create(
        model=settings.anthropic_model,
        max_tokens=512,
        system=SELLER_PROMPT,
        messages=[{"role": "user", "content": user_content}],
    )
    return _parse_llm_json(_llm_text(response))


async def suggest_upsell(
    selected: Product,
    merchant_id: str,
    *,
    session: AsyncSession | None = None,
    session_id: str = "default",
    intent: Any | None = None,
    primary_price: float | None = None,
    llm_client: Any | None = None,
    use_llm: bool = False,
) -> UpsellSuggestion | None:
    """Seller agent: propose the merchant's best in-stock complement to `selected`.

    Candidates always come from the deterministic catalog lookup (tagged,
    in-stock). With `use_llm`, the seller LLM picks among THOSE candidates and
    writes the pitch; anything unusable (error, bad JSON, unknown id) falls
    back to cheapest-first + template reason. Price always comes from the DB.
    """
    async with _session_or(session) as s:
        rows = (
            await s.scalars(
                select(ProductModel).where(
                    ProductModel.merchant_id == merchant_id,
                    ProductModel.id != selected.id,
                )
            )
        ).all()
        wanted = normalize_category(selected.category)
        complements = [
            p
            for p in rows
            if wanted and any(normalize_category(c) == wanted for c in (p.accessory_for_categories or []))
        ]
        if not complements:
            await _log_declined(session_id, selected, merchant_id, "no complement-tagged products")
            return None
        stock_rows = (
            await s.execute(
                select(VariantModel.product_id, VariantModel.stock_qty).where(
                    VariantModel.product_id.in_([p.id for p in complements])
                )
            )
        ).all()
        # Keep only products with at least one variant actually on the shelf.
        in_stock = {pid for pid, qty in stock_rows if qty > 0}
        complements = [p for p in complements if p.id in in_stock]
        if not complements:
            await _log_declined(session_id, selected, merchant_id, "complements out of stock")
            return None
        complements.sort(key=lambda p: (p.base_price, p.id))
        chosen = complements[0]
        reason_source = "template"

    if use_llm:
        client = llm_client if llm_client is not None else resolve_llm_client()
        if client is not None:
            try:
                payload = [
                    {"id": p.id, "name": p.name, "price": float(p.base_price)}
                    for p in complements
                ]
                pick = await _seller_choose_llm(
                    payload, selected=selected, intent=intent,
                    primary_price=primary_price, client=client,
                )
                by_id = {p.id: p for p in complements}
                picked_id = pick.get("product_id")
                picked_reason = pick.get("reason")
                if picked_id not in by_id or not isinstance(picked_reason, str) or not picked_reason.strip():
                    raise LLMNegotiationError(f"seller LLM returned unusable pick: {picked_id!r}")
                chosen = by_id[picked_id]
                reason = picked_reason.strip()
                reason_source = "llm"
            except Exception as exc:  # noqa: BLE001 — fallback is the contract
                logger.warning("seller LLM unusable, deterministic fallback: %s", exc)
                reason_source = "llm_fallback"
        else:
            reason_source = "llm_fallback"

    if reason_source != "llm":
        reason = _seller_reason(selected, chosen.name, float(chosen.base_price), intent, primary_price)
    suggestion = UpsellSuggestion(
        product=Product.model_validate(chosen, from_attributes=True),
        reason=reason,
        price=float(chosen.base_price),
        requires_policy_check=True,
        reason_source=reason_source,
    )
    await audit_trail.log_event(
        session_id,
        "upsell_suggested",
        {
            "selected_product_id": selected.id,
            "product_id": chosen.id,
            "price": float(chosen.base_price),
            "reason": suggestion.reason,
            "reason_source": reason_source,
        },
        message=f"Seller proposed {chosen.name} at INR {float(chosen.base_price):,.0f} for {selected.name}.",
    )
    return suggestion


def _seller_reason(
    selected: Product,
    accessory_name: str,
    accessory_price: float,
    intent: Any | None,
    primary_price: float | None,
) -> str:
    """Deterministic sales pitch: use-case fit + price math, no LLM."""
    category = (selected.category or "product").lower()
    base = f"Frequently bought with {selected.name}"
    use_case = ""
    if intent is not None:
        raw = getattr(intent, "raw_message", "") or ""
        use_case_hint = "college" if "college" in raw.lower() else ""
        prefs = getattr(intent, "soft_preferences", {}) or {}
        top_pref = max(prefs, key=lambda k: prefs[k]) if prefs else ""
        parts = [
            f"{use_case_hint} use" if use_case_hint else "",
            top_pref.replace("_", " ") if top_pref else "",
        ]
        why = " and ".join(p for p in parts if p)
        use_case = f" — fits {why} alongside this {category}" if why else ""
    if primary_price:
        ratio = accessory_price / primary_price if primary_price > 0 else 0.0
        return f"{base}{use_case}: {accessory_name} at INR {accessory_price:,.0f} (~{ratio:.0%} of the primary)."
    return f"{base}{use_case}: {accessory_name} at INR {accessory_price:,.0f}."


def evaluate_upsell(
    suggestion: UpsellSuggestion,
    *,
    primary_price: float,
    intent: Any | None = None,
    policy: Any | None = None,
) -> BuyerVerdict:
    """Deterministic guard base for the buyer verdict. Pure arithmetic, advisory only.

    Worth = within budget headroom AND within delegated cap AND accessory
    costs at most `WORTH_PRICE_RATIO` of the primary. `review_upsell` uses this
    as the fallback and as the hard-guard veto over the buyer LLM.
    Never authorizes money; the human decides and the gate re-checks.
    """
    price = float(suggestion.price)
    ratio = price / primary_price if primary_price > 0 else 0.0
    within_budget = True
    budget_ceiling: float | None = None
    if intent is not None:
        constraints: Mapping[str, Any] = getattr(intent, "hard_constraints", {}) or {}
        ceiling = constraints.get("max_price")
        if isinstance(ceiling, bool):
            ceiling = None
        if isinstance(ceiling, (int, float)):
            budget_ceiling = float(ceiling)
            within_budget = (primary_price + price) <= budget_ceiling
    within_cap = True
    cap_reasons: list[str] = []
    if policy is not None:
        try:
            allowed = policy.category_allowed(suggestion.product.category)
        except Exception:
            allowed = True
        cap_amount = getattr(policy, "max_transaction_amount", None)
        amount_ok = price <= float(cap_amount) if isinstance(cap_amount, (int, float)) else True
        within_cap = bool(allowed and amount_ok)
        if not allowed:
            cap_reasons.append(f"category {suggestion.product.category!r} outside delegation")
        if not amount_ok:
            cap_reasons.append(f"INR {price:,.0f} exceeds per-transaction cap")
    cheap_enough = ratio <= WORTH_PRICE_RATIO
    worth_it = bool(within_budget and within_cap and cheap_enough)
    if worth_it:
        rationale = (
            f"Worth it: {suggestion.product.name} at INR {price:,.0f} is ~{ratio:.0%} of the "
            f"INR {primary_price:,.0f} primary"
        )
        if budget_ceiling is not None:
            rationale += f" and keeps the bundle within the INR {budget_ceiling:,.0f} budget"
        rationale += " — recommend accepting if you want the accessory."
    else:
        blockers = list(cap_reasons)
        if not within_budget and budget_ceiling is not None:
            blockers.append(
                f"bundle INR {primary_price + price:,.0f} exceeds budget INR {budget_ceiling:,.0f}"
            )
        if within_budget and within_cap and not cheap_enough:
            blockers.append(f"~{ratio:.0%} of primary exceeds the {WORTH_PRICE_RATIO:.0%} accessory heuristic")
        rationale = f"Not worth it: {'; '.join(blockers) or 'fails the value check'} — recommend skipping."
    return BuyerVerdict(
        worth_it=worth_it,
        rationale=rationale,
        price_ratio=round(ratio, 6),
        within_budget=within_budget,
        within_cap=within_cap,
    )


async def _buyer_judge_llm(
    suggestion: UpsellSuggestion,
    *,
    primary_price: float,
    intent: Any | None,
    policy: Any | None,
    client: Any,
) -> dict[str, Any]:
    """Buyer LLM: worth judgment + rationale. Guards applied by the caller."""
    settings = get_settings()
    user_content = json.dumps(
        {
            "offer": {
                "product_id": suggestion.product.id,
                "name": suggestion.product.name,
                "price": float(suggestion.price),
                "seller_reason": suggestion.reason,
            },
            "primary_price": primary_price,
            "price_ratio": round(float(suggestion.price) / primary_price, 4) if primary_price > 0 else 0.0,
            "intent": {
                "category": getattr(intent, "category", ""),
                "hard_constraints": getattr(intent, "hard_constraints", {}),
                "soft_preferences": getattr(intent, "soft_preferences", {}),
                "raw_message": getattr(intent, "raw_message", ""),
            },
            "delegation": {
                "max_transaction_amount": getattr(policy, "max_transaction_amount", None),
                "allowed_categories": getattr(policy, "allowed_categories", None),
            },
        }
    )
    response = await client.messages.create(
        model=settings.anthropic_model,
        max_tokens=512,
        system=BUYER_PROMPT,
        messages=[{"role": "user", "content": user_content}],
    )
    return _parse_llm_json(_llm_text(response))


async def review_upsell(
    suggestion: UpsellSuggestion,
    *,
    primary_price: float,
    intent: Any | None = None,
    policy: Any | None = None,
    session_id: str = "default",
    db: AsyncSession | None = None,
    llm_client: Any | None = None,
    use_llm: bool = False,
) -> BuyerVerdict:
    """Buyer agent decision point: judge the seller's offer and audit-log it.

    With `use_llm`, the buyer LLM writes the verdict; deterministic hard
    guards (budget headroom, delegated cap/category) still veto a `worth_it`,
    and any LLM failure falls back to the deterministic verdict.
    """
    base = evaluate_upsell(suggestion, primary_price=primary_price, intent=intent, policy=policy)
    verdict = base
    if use_llm:
        client = llm_client if llm_client is not None else resolve_llm_client()
        if client is not None:
            try:
                judgment = await _buyer_judge_llm(
                    suggestion, primary_price=primary_price, intent=intent,
                    policy=policy, client=client,
                )
                llm_worth = judgment.get("worth_it")
                llm_rationale = judgment.get("rationale")
                if not isinstance(llm_worth, bool) or not isinstance(llm_rationale, str) or not llm_rationale.strip():
                    raise LLMNegotiationError(f"buyer LLM returned unusable judgment: {judgment!r}")
                rationale = llm_rationale.strip()
                worth_it = bool(llm_worth and base.within_budget and base.within_cap)
                if llm_worth and not worth_it:
                    vetoed = [
                        r for r, ok in (
                            ("over budget", base.within_budget),
                            ("outside delegation", base.within_cap),
                        ) if not ok
                    ]
                    rationale += f" [Buyer LLM said worth it; hard guard vetoed: {', '.join(vetoed)}.]"
                verdict = base.model_copy(
                    update={"worth_it": worth_it, "rationale": rationale, "source": "llm"}
                )
            except Exception as exc:  # noqa: BLE001 — fallback is the contract
                logger.warning("buyer LLM unusable, deterministic fallback: %s", exc)
                verdict = base.model_copy(update={"source": "llm_fallback"})
        else:
            verdict = base.model_copy(update={"source": "llm_fallback"})
    await audit_trail.log_event(
        session_id,
        "buyer_verdict",
        {
            "product_id": suggestion.product.id,
            "price": float(suggestion.price),
            "price_ratio": verdict.price_ratio,
            "worth_it": verdict.worth_it,
            "within_budget": verdict.within_budget,
            "within_cap": verdict.within_cap,
            "rationale": verdict.rationale,
            "source": verdict.source,
        },
        message=(
            f"Buyer review: {suggestion.product.name} is "
            f"{'worth it' if verdict.worth_it else 'not worth it'} — {verdict.rationale}"
        ),
        db=db,
    )
    return verdict



async def _log_declined(session_id: str, selected: Product, merchant_id: str, reason: str) -> None:
    await audit_trail.log_event(
        session_id,
        "upsell_declined",
        {"selected_product_id": selected.id, "merchant_id": merchant_id, "reason": reason},
        message=f"No upsell offered for {selected.name}: {reason}.",
    )