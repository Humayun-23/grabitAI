"""Intent extraction tests.

Two layers:
1. Deterministic parser/normalizer tests (no network, always run) using fake
   LLM clients with canned — including messy — responses.
2. Live tests against the real model for the three scripted fixture queries,
   skipped unless ANTHROPIC_API_KEY is configured. Directional assertions only
   (weight ordering, not exact floats); weights must sum to 1 after our
   renormalization.
"""

import json
import math
from types import SimpleNamespace

import pytest
from anthropic import APIError

from app.core.config import get_settings
from app.services.intent_extraction import (
    Intent,
    IntentExtractionError,
    extract_intent,
    intent_from_llm_payload,
)

QUERY_1 = "Find me a laptop for college under ₹6,000. Battery life matters more than gaming."
QUERY_2 = "I want the cheapest phone."
QUERY_3 = "I don't want any hassle, easy returns are important"

CATEGORY_UNSET_VALUES = {"", "unspecified", "unknown", "none", "any", "general"}


def _fake_client(payload: dict | str):
    """AsyncAnthropic stand-in returning a canned single text block."""

    class FakeMessages:
        async def create(self, **kwargs):
            assert kwargs["model"] == get_settings().anthropic_model
            text = payload if isinstance(payload, str) else json.dumps(payload)
            return SimpleNamespace(content=[SimpleNamespace(type="text", text=text)])

    return SimpleNamespace(messages=FakeMessages())


def weight_of(intent: Intent, *substrings: str) -> float:
    """Highest weight among preference keys containing any substring (0 if absent)."""
    matches = [
        weight
        for key, weight in intent.soft_preferences.items()
        if any(sub in key for sub in substrings)
    ]
    return max(matches) if matches else 0.0


def returns_keys() -> tuple[str, ...]:
    return ("return", "refund", "hassle")


# --- deterministic parsing / normalization ---------------------------------


async def test_plain_json_payload_parses() -> None:
    client = _fake_client(
        {
            "category": "laptop",
            "hard_constraints": {"max_price": 6000},
            "soft_preferences": {"battery_life": 3, "gaming_performance": 1},
        }
    )
    intent = await extract_intent(QUERY_1, client=client)
    assert intent.category == "laptop"
    assert intent.hard_constraints == {"max_price": 6000}
    assert intent.soft_preferences == {"battery_life": 0.75, "gaming_performance": 0.25}
    assert intent.raw_message == QUERY_1


async def test_fenced_json_is_stripped() -> None:
    fenced = '```json\n{"category": "phone", "hard_constraints": {}, "soft_preferences": {"price": 5}}\n```'
    intent = await extract_intent(QUERY_2, client=_fake_client(fenced))
    assert intent.category == "phone"
    assert intent.soft_preferences == {"price": 1.0}


async def test_weights_always_renormalize_to_one() -> None:
    payload = {
        "category": "",
        "hard_constraints": {},
        "soft_preferences": {"return_policy": 7, "price": 3, "durability": 0.5},
    }
    intent = await extract_intent(QUERY_3, client=_fake_client(payload))
    assert math.isclose(sum(intent.soft_preferences.values()), 1.0, abs_tol=1e-6)


async def test_nonpositive_and_nonnumeric_weights_dropped() -> None:
    payload = {
        "category": "laptop",
        "hard_constraints": {},
        "soft_preferences": {
            "price": -2,
            "battery_life": "high",
            "durability": True,
            "gaming_performance": 4,
        },
    }
    intent = intent_from_llm_payload(payload, QUERY_1)
    assert set(intent.soft_preferences) == {"gaming_performance"}
    assert intent.soft_preferences == {"gaming_performance": 1.0}


async def test_missing_category_defaults_to_empty_string() -> None:
    intent = await extract_intent(QUERY_3, client=_fake_client({"hard_constraints": {}}))
    assert intent.category == ""
    assert intent.hard_constraints == {}
    assert intent.soft_preferences == {}


async def test_non_object_output_raises() -> None:
    fake = _fake_client("I found some great laptops for you!")
    with pytest.raises(IntentExtractionError, match="not valid JSON|not a JSON object"):
        await extract_intent(QUERY_1, client=fake)


async def test_live_call_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "anthropic_api_key", "")
    with pytest.raises(RuntimeError, match="ANTHROPIC_API_KEY"):
        await extract_intent(QUERY_1)


# --- scripted fixture queries through a mocked LLM (CI-safe) -----------------

MOCKED_LLM_PAYLOADS: dict[str, dict] = {
    QUERY_1: {
        "category": "laptops",
        "hard_constraints": {"max_price": 6000},
        "soft_preferences": {
            "battery_life": 0.45,
            "price": 0.3,
            "gaming_performance": 0.15,
            "merchant_reliability": 0.1,
        },
    },
    QUERY_2: {
        "category": "phone",
        "hard_constraints": {},
        "soft_preferences": {"price": 0.8, "merchant_reliability": 0.2},
    },
    QUERY_3: {
        "category": "",
        "hard_constraints": {},
        "soft_preferences": {
            "easy_returns": 0.5,
            "refund_flexibility": 0.2,
            "merchant_reliability": 0.2,
            "price": 0.1,
        },
    },
}


class TestMockedScriptedQueries:
    """Same directional assertions as TestLiveFixtureQueries, but the
    Anthropic response is stubbed so they run in CI without an API key."""

    @pytest.fixture(scope="class")
    @classmethod
    async def intents(cls) -> dict[str, Intent]:
        return {
            q: await extract_intent(q, client=_fake_client(MOCKED_LLM_PAYLOADS[q]))
            for q in (QUERY_1, QUERY_2, QUERY_3)
        }

    async def test_payloads_validate_against_intent_schema(self, intents: dict[str, Intent]) -> None:
        for query, intent in intents.items():
            assert isinstance(intent, Intent)
            reparsed = Intent.model_validate(intent.model_dump())
            assert reparsed.category == intent.category
            assert reparsed.raw_message == query
            assert math.isclose(sum(intent.soft_preferences.values()), 1.0, abs_tol=1e-6)

    async def test_query_1_laptop_budget_battery_over_gaming(self, intents: dict[str, Intent]) -> None:
        intent = intents[QUERY_1]
        assert "laptop" in intent.category
        assert intent.hard_constraints.get("max_price") == 6000
        battery = weight_of(intent, "batter")
        gaming = weight_of(intent, "gaming")
        assert battery > gaming, f"weights={intent.soft_preferences}"
        assert math.isclose(sum(intent.soft_preferences.values()), 1.0, abs_tol=1e-6)

    async def test_query_2_phone_with_price_dominant(self, intents: dict[str, Intent]) -> None:
        intent = intents[QUERY_2]
        assert intent.category.startswith("phone"), intent.category
        price = weight_of(intent, "price")
        assert price > 0 and price == max(intent.soft_preferences.values()), f"weights={intent.soft_preferences}"

    async def test_query_3_no_category_no_price_returns_policy_dominant(self, intents: dict[str, Intent]) -> None:
        intent = intents[QUERY_3]
        assert intent.category in CATEGORY_UNSET_VALUES, intent.category
        assert not any("price" in k for k in intent.hard_constraints), intent.hard_constraints
        returns = weight_of(intent, *returns_keys())
        assert returns > 0, f"weights={intent.soft_preferences}"
        others = [w for k, w in intent.soft_preferences.items() if not any(s in k for s in returns_keys())]
        assert all(returns >= w for w in others), f"weights={intent.soft_preferences}"


# --- live fixture queries (directional assertions only) ----------------------

live_enabled = bool(get_settings().anthropic_api_key)


@pytest.mark.skipif(not live_enabled, reason="ANTHROPIC_API_KEY not configured")
class TestLiveFixtureQueries:
    @pytest.fixture(scope="class")
    @classmethod
    async def intents(cls) -> dict[str, Intent]:
        """Live-model probe: provider outages (sunset model, 5xx, network)
        skip the class; contract failures still surface in the test bodies."""
        try:
            return {q: await extract_intent(q) for q in (QUERY_1, QUERY_2, QUERY_3)}
        except APIError as exc:
            pytest.skip(f"live LLM unreachable: {type(exc).__name__}: {exc}")

    async def test_query_1_laptop_budget_battery_over_gaming(self, intents: dict[str, Intent]) -> None:
        intent = intents[QUERY_1]
        assert "laptop" in intent.category
        assert intent.hard_constraints.get("max_price") == 6000
        battery = weight_of(intent, "batter")
        gaming = weight_of(intent, "gaming")
        assert battery > gaming, f"weights={intent.soft_preferences}"
        assert math.isclose(sum(intent.soft_preferences.values()), 1.0, abs_tol=1e-6)

    async def test_query_2_phone_with_price_dominant(self, intents: dict[str, Intent]) -> None:
        intent = intents[QUERY_2]
        assert intent.category.startswith("phone"), intent.category
        price = weight_of(intent, "price")
        assert price > 0 and price == max(intent.soft_preferences.values()), f"weights={intent.soft_preferences}"

    async def test_query_3_no_category_no_price_returns_policy_dominant(self, intents: dict[str, Intent]) -> None:
        intent = intents[QUERY_3]
        assert intent.category in CATEGORY_UNSET_VALUES, intent.category
        assert not any("price" in k for k in intent.hard_constraints), intent.hard_constraints
        returns = weight_of(intent, *returns_keys())
        assert returns > 0, f"weights={intent.soft_preferences}"
        others = [w for k, w in intent.soft_preferences.items() if not any(s in k for s in returns_keys())]
        assert all(returns >= w for w in others), f"weights={intent.soft_preferences}"

    async def test_weights_sum_to_one(self, intents: dict[str, Intent]) -> None:
        for intent in intents.values():
            assert math.isclose(sum(intent.soft_preferences.values()), 1.0, abs_tol=1e-6)
