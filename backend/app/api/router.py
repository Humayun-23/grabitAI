from fastapi import APIRouter

from app.api.demo import router as demo_router
from app.api.routes import commerce, health, merchant, payments

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(commerce.router)
api_router.include_router(payments.webhook_router)
api_router.include_router(payments.checkout_router)
api_router.include_router(merchant.router)
api_router.include_router(demo_router)
