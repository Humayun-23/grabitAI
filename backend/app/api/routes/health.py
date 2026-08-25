from fastapi import APIRouter
from sqlalchemy import text

from app.core.db import engine
from app.core.redis import get_redis

router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict:
    components: dict[str, str] = {}

    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        components["database"] = "ok"
    except Exception:
        components["database"] = "unavailable"

    try:
        redis = await get_redis()
        await redis.ping()
        components["redis"] = "ok"
    except Exception:
        components["redis"] = "unavailable"

    return {"status": "ok" if all(v == "ok" for v in components.values()) else "degraded", "components": components}
