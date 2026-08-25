"""Optimizer output schemas: scored candidates for ranking and audit display."""

from pydantic import BaseModel, Field

from app.schemas.commerce import Product


class ScoredCandidate(BaseModel):
    """A hard-constraint-passing product with its transparent rubric score.

    `score_breakdown` holds each weighted feature's contribution
    (normalized feature value x weight), keyed by canonical feature name;
    `score` equals the sum of the breakdown. Both are returned for every
    candidate -- the audit trail needs the full arithmetic, not just the winner.
    """

    product: Product
    score: float = Field(ge=0, le=1)
    score_breakdown: dict[str, float] = {}
    explanation: str = ""
