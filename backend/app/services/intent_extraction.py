"""Intent extraction: natural-language shopping request -> structured Intent.

Single LLM call (Anthropic claude-sonnet-4-6). This is deliberately NOT
general-purpose NLU: the contract is reliable parsing of constraint/preference
phrasing for our scripted query shapes. The model proposes relative preference
magnitudes; we own the arithmetic (weights are renormalized to sum to 1.0).
"""

import json
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from app.core.config import get_settings
from app.services import audit_trail
from app.services.taxonomy import normalize_category

logger = logging.getLogger("grabitai.intent")

SYSTEM_PROMPT = """You extract structured shopping intent from a user message.

Return ONLY valid JSON — no markdown fences, no preamble, no commentary — exactly matching this schema:
{
  "category": string,
  "hard_constraints": object,
  "soft_preferences": object
}

Field rules:
- "category": product category in lowercase singular form ("laptop",
  "phone", ...). Use "" if no category is stated or clearly implied.
- "hard_constraints": absolute pass/fail requirements that filter candidates
  out. Budget phrasing maps to "max_price" as a number
  ("under ₹60,000" -> {"max_price": 60000}). Empty object if none.
- "soft_preferences": what matters for RANKING, name -> relative weight
  (0..1). Prefer these names: price, battery_life, gaming_performance,
  camera_quality, return_policy, merchant_reliability, delivery_speed,
  durability.

Extraction rules:
1. Hard constraints must be satisfiable yes/no conditions (budgets,
   deadlines, size limits). Never put ranking preferences here.
2. Soft preference weights encode RELATIVE importance from phrasing:
   "battery life matters more than gaming" means
   battery_life > gaming_performance.
3. Weights need not sum to 1 — only relative magnitude matters; the caller
   normalizes them.
"""


class Intent(BaseModel):
    category: str = ""
    hard_constraints: dict[str, Any] = Field(default_factory=dict)
    soft_preferences: dict[str, float] = Field(default_factory=dict)
    raw_message: str = ""


class IntentExtractionError(RuntimeError):
    """LLM output could not be parsed into an Intent."""


def _parse_json_payload(text: str) -> dict[str, Any]:
    cleaned = text.strip()
    fence_match = re.search(r"```(?:json)?\s*(.*?)\s*```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)
    try:
        data = json.loads(cleaned)
    except json.JSONDecodeError as exc:
        raise IntentExtractionError(f"LLM output is not valid JSON: {text[:200]!r}") from exc
    if not isinstance(data, dict):
        raise IntentExtractionError(f"LLM output is not a JSON object: {text[:200]!r}")
    return data


def _normalize_preferences(raw: Any) -> dict[str, float]:
    """Drop non-numeric/non-positive entries, lowercase keys, renormalize to sum 1."""
    if not isinstance(raw, dict):
        return {}
    cleaned = {
        str(key).strip().lower(): float(value)
        for key, value in raw.items()
        if isinstance(value, int | float) and not isinstance(value, bool) and value > 0
    }
    total = sum(cleaned.values())
    return {key: weight / total for key, weight in cleaned.items()}


def intent_from_llm_payload(payload: dict[str, Any], user_message: str) -> Intent:
    """Build an Intent from a parsed LLM JSON object (also used directly by tests)."""
    category = payload.get("category") or ""
    hard = payload.get("hard_constraints")
    return Intent(
        category=normalize_category(str(category)),
        hard_constraints={str(k): v for k, v in hard.items()} if isinstance(hard, dict) else {},
        soft_preferences=_normalize_preferences(payload.get("soft_preferences")),
        raw_message=user_message,
    )


def _get_client():
    settings = get_settings()
    if not settings.anthropic_api_key:
        raise RuntimeError("ANTHROPIC_API_KEY not configured; set it in the environment or backend/.env")
    from anthropic import AsyncAnthropic  # lazy: only needed when actually extracting

    return (
        AsyncAnthropic(api_key=settings.anthropic_api_key, base_url=settings.anthropic_base_url)
        if settings.anthropic_base_url
        else AsyncAnthropic(api_key=settings.anthropic_api_key)
    )


async def extract_intent(
    user_message: str, *, client: Any | None = None, session_id: str = "default"
) -> Intent:
    """Extract shopping intent via one LLM call.

    `client` injects an AsyncAnthropic-compatible client (tests pass fakes);
    production resolves one from settings.
    """
    anthropic_client = client if client is not None else _get_client()
    settings = get_settings()
    response = await anthropic_client.messages.create(
        model=settings.anthropic_model,
        max_tokens=1024,
        system=SYSTEM_PROMPT,
        messages=[{"role": "user", "content": user_message}],
    )
    text = "".join(block.text for block in response.content if getattr(block, "type", "") == "text")
    logger.info("intent LLM call done: model=%s chars=%d", settings.anthropic_model, len(text))

    try:
        intent = intent_from_llm_payload(_parse_json_payload(text), user_message)
    except IntentExtractionError as exc:
        await audit_trail.log_event(
            session_id,
            "intent_extracted",
            {"raw_message": user_message, "error": str(exc)},
            status="failed",
            message=f"Intent extraction failed: {exc}",
        )
        raise
    await audit_trail.log_event(
        session_id,
        "intent_extracted",
        {
            "category": intent.category,
            "hard_constraints": intent.hard_constraints,
            "soft_preferences": intent.soft_preferences,
        },
        message=(
            f"Parsed intent: {intent.category or 'any category'}; "
            f"{len(intent.hard_constraints)} hard constraint(s), "
            f"{len(intent.soft_preferences)} preference weight(s)."
        ),
    )
    return intent

