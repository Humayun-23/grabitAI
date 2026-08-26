"""Merchant Growth Console HTTP surface: read-only revenue attribution."""

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.merchant import MerchantMetrics
from app.services import merchant_metrics

router = APIRouter(prefix="/api/merchant", tags=["merchant"])


@router.get("/metrics", response_model=MerchantMetrics)
async def get_metrics(
    recent: int = Query(default=20, ge=1, le=100),
    session: AsyncSession = Depends(get_db),
) -> MerchantMetrics:
    """AI-buyer revenue attribution: confirmed revenue, AOV, upsell attach
    rate, and per-session AOV uplift. Pure projection of gated orders —
    the console cannot disagree with the audit trail."""
    return await merchant_metrics.growth_metrics(session, recent_limit=recent)
