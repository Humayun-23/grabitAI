from fastapi import APIRouter

from app.api.demo import router as demo_router
from app.api.routes import audit_verify, commerce, health, merchant, payments

api_router = APIRouter()
api_router.include_router(health.router)
api_router.include_router(commerce.router)
api_router.include_router(payments.webhook_router)
api_router.include_router(payments.checkout_router)
api_router.include_router(payments.orders_router)
api_router.include_router(merchant.router)
api_router.include_router(audit_verify.router)
api_router.include_router(demo_router)
