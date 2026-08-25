"""Purchase optimizer: deterministic weighted-rubric ranking of catalog candidates.

Pure arithmetic over min-max normalized features -- deliberately no LLM call in
this module (AGENTS.md hard rule). Weights come from Intent.soft_preferences;
features are normalized across the surviving candidate set so raw scales never
leak into the score:

    score(candidate) = sum(feature: normalized(feature, candidate) * weight(feature))

Scorable features and where they come from:
- battery      extensions.electronics.battery_hours (higher is better)
- price        product.base_price, inverted (cheaper scores higher)
- gaming       extensions.electronics.gaming_benchmark_score (higher is better)
- reliability  merchants[product.merchant_id].reliability_score -- only when the
               caller supplies the merchant map; Merchant data is not on Product.

Preference keys are matched to features by substring ("battery_life" ->
battery). Weights for preferences with no scorable feature yet ("return_policy"
until policies are wired in) are redistributed pro rata across the scorable
features so a single unsupported preference cannot silently deflate every
candidate's absolute score.

Normalization is min-max across survivors with these documented edge rules:
- identical values (span == 0) all normalize to 0.0 -- a feature nobody differs
  on must not manufacture a winner;
- missing values normalize to 0.0 but never stretch the min/max range.

Determinism: same inputs -> same output, always. Ordering is score-descending
with product-id ascending as tiebreak.
"""

from collections.abc import Mapping

from app.schemas.commerce import Merchant, Product
from app.schemas.optimizer import ScoredCandidate
from app.services import audit_trail
from app.services.intent_extraction import Intent
from app.services.taxonomy import normalize_category

# Preference-key substrings -> canonical feature name. First match wins.
_FEATURE_KEYS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("battery", ("batter",)),
    ("price", ("price",)),
    ("gaming", ("gaming",)),
    ("reliability", ("reliab",)),
)


def feature_weights(intent: Intent) -> dict[str, float]:
    """Map soft_preferences onto scorable features; renormalized to sum to 1."""
    matched: dict[str, float] = {}
    for pref, weight in intent.soft_preferences.items():
        for feature, needles in _FEATURE_KEYS:
            if any(needle in pref.lower() for needle in needles):
                matched[feature] = matched.get(feature, 0.0) + float(weight)
                break
    total = sum(matched.values())
    if total <= 0:
        return {}
    return {feature: round(weight / total, 6) for feature, weight in sorted(matched.items())}


def filter_candidates(
    candidates: list[Product],
    intent: Intent,
    *,
    available_product_ids: set[str] | None = None,
) -> list[Product]:
    """Drop candidates violating hard constraints, in this order:

    1. wrong category (skipped entirely when intent.category is empty),
    2. over budget (max_price is an inclusive ceiling),
    3. out of stock (only enforced when the caller passes inventory info,
       since stock lives on variants, not Product).
    """
    max_price = intent.hard_constraints.get("max_price")
    survivors: list[Product] = []
    for product in candidates:
        if intent.category and normalize_category(product.category) != normalize_category(intent.category):
            continue
        if isinstance(max_price, int | float) and not isinstance(max_price, bool) and product.base_price > max_price:
            continue
        if available_product_ids is not None and product.id not in available_product_ids:
            continue
        survivors.append(product)
    return survivors


def _min_max(values: Mapping[str, float | None]) -> dict[str, float]:
    """Min-max normalize to [0, 1]; missing values -> 0.0 without stretching range."""
    present = [v for v in values.values() if v is not None]
    if not present:
        return {key: 0.0 for key in values}
    lo, hi = min(present), max(present)
    span = hi - lo
    if span == 0:
        return {key: 0.0 for key in values}
    return {key: ((v - lo) / span if v is not None else 0.0) for key, v in values.items()}


def _raw_feature_series(
    products: list[Product], weights: dict[str, float], merchants: Mapping[str, Merchant] | None
) -> dict[str, dict[str, float | None]]:
    """Per-feature raw values keyed by product id; price is negated (inverted)."""
    series: dict[str, dict[str, float | None]] = {}

    def electronics_value(p: Product, field: str) -> float | None:
        ext = p.electronics()
        return getattr(ext, field) if ext is not None else None

    if "battery" in weights:
        series["battery"] = {p.id: electronics_value(p, "battery_hours") for p in products}
    if "price" in weights:
        series["price"] = {p.id: -p.base_price for p in products}
    if "gaming" in weights:
        series["gaming"] = {p.id: electronics_value(p, "gaming_benchmark_score") for p in products}
    if "reliability" in weights and merchants is not None:
        series["reliability"] = {
            p.id: merchants[p.merchant_id].reliability_score if p.merchant_id in merchants else None
            for p in products
        }
    return series


def _explain(
    breakdown: dict[str, float],
    norms: dict[str, float],
    weights: dict[str, float],
    sole_candidate: bool,
) -> str:
    if not breakdown or all(v == 0.0 for v in breakdown.values()):
        base = "Passed hard constraints; no stated priority differentiated this candidate."
    else:
        top_feature = max(sorted(breakdown), key=lambda f: breakdown[f])
        base = (
            f"Selected because {top_feature} scored {norms[top_feature]:.2f}, "
            f"weighted at {weights[top_feature]:.2f} per your stated priority."
        )
    return f"Only candidate passing hard constraints. {base}" if sole_candidate else base


async def score_candidates(
    candidates: list[Product],
    intent: Intent,
    *,
    merchants: Mapping[str, Merchant] | None = None,
    available_product_ids: set[str] | None = None,
    session_id: str = "default",
) -> list[ScoredCandidate]:
    """Audit-logged wrapper around the pure scorer: same inputs -> same output,
    plus one `optimizer_scored` decision event carrying the winner's
    score_breakdown for the live trace."""
    scored = _score(candidates, intent, merchants=merchants, available_product_ids=available_product_ids)
    weights = feature_weights(intent)
    top = scored[0] if scored else None
    await audit_trail.log_event(
        session_id,
        "optimizer_scored",
        {
            "weights": weights,
            "candidates_in": len(candidates),
            "survivors": len(scored),
            "top_product_id": top.product.id if top else None,
            "top_score": top.score if top else 0.0,
            "score_breakdown": top.score_breakdown if top else {},
        },
        message=(
            f"Ranked {len(scored)} candidate(s); "
            + (f"winner {top.product.id} at {top.score:.3f}." if top else "no survivors.")
        ),
    )
    return scored


def _score(
    candidates: list[Product],
    intent: Intent,
    *,
    merchants: Mapping[str, Merchant] | None = None,
    available_product_ids: set[str] | None = None,
) -> list[ScoredCandidate]:
    """Filter by hard constraints, then min-max normalize and weighted-rubric
    score every survivor. Returns ALL survivors with full score_breakdown,
    best first (score desc, id asc tiebreak). Pure arithmetic; no LLM."""
    survivors = filter_candidates(candidates, intent, available_product_ids=available_product_ids)
    weights = feature_weights(intent)
    if not survivors or not weights:
        return [
            ScoredCandidate(
                product=p,
                score=0.0,
                score_breakdown={},
                explanation=_explain({}, {}, {}, len(survivors) == 1),
            )
            for p in sorted(survivors, key=lambda p: p.id)
        ]

    raw = _raw_feature_series(survivors, weights, merchants)
    normalized = {feature: _min_max(series) for feature, series in raw.items()}

    scored: list[ScoredCandidate] = []
    for product in survivors:
        breakdown: dict[str, float] = {}
        for feature in sorted(weights):
            norm = normalized.get(feature, {}).get(product.id, 0.0)
            breakdown[feature] = round(norm * weights[feature], 6)
        score = round(sum(breakdown.values()), 6)
        norms_for_product = {
            feature: normalized.get(feature, {}).get(product.id, 0.0) for feature in sorted(weights)
        }
        scored.append(
            ScoredCandidate(
                product=product,
                score=score,
                score_breakdown=breakdown,
                explanation=_explain(breakdown, norms_for_product, weights, len(survivors) == 1),
            )
        )
    scored.sort(key=lambda s: (-s.score, s.product.id))
    return scored
