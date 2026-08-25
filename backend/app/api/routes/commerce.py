"""HTTP exposure of app.services.commerce_tools for external consumers."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_db
from app.schemas.commerce import Availability, Fulfillment, Policy, Product
from app.services import commerce_tools
from app.services.commerce_tools import NotFound

router = APIRouter(prefix="/api/commerce", tags=["commerce"])


def _not_found(exc: NotFound) -> HTTPException:
    return HTTPException(status_code=404, detail=str(exc))


@router.get("/products")
async def list_products(
    category: str = "laptops",
    max_price: float | None = None,
    session: AsyncSession = Depends(get_db),
) -> list[Product]:
    return await commerce_tools.search_products(category, max_price, session=session)


@router.get("/products/{product_id}")
async def read_product(product_id: str, session: AsyncSession = Depends(get_db)) -> Product:
    try:
        return await commerce_tools.get_product(product_id, session=session)
    except NotFound as exc:
        raise _not_found(exc) from exc


@router.get("/products/{product_id}/policies")
async def read_policies(product_id: str, session: AsyncSession = Depends(get_db)) -> Policy:
    try:
        return await commerce_tools.get_policies(product_id, session=session)
    except NotFound as exc:
        raise _not_found(exc) from exc


@router.get("/products/{product_id}/fulfillment")
async def read_fulfillment(product_id: str, session: AsyncSession = Depends(get_db)) -> list[Fulfillment]:
    try:
        return await commerce_tools.get_fulfillment_options(product_id, session=session)
    except NotFound as exc:
        raise _not_found(exc) from exc


@router.get("/variants/{variant_id}/inventory")
async def read_inventory(variant_id: str, session: AsyncSession = Depends(get_db)) -> Availability:
    try:
        return await commerce_tools.check_inventory(variant_id, session=session)
    except NotFound as exc:
        raise _not_found(exc) from exc


@router.get("/variants/{variant_id}/price")
async def read_price(variant_id: str, session: AsyncSession = Depends(get_db)) -> dict[str, float]:
    try:
        return {"price": await commerce_tools.get_price(variant_id, session=session)}
    except NotFound as exc:
        raise _not_found(exc) from exc


class CalculateTotalRequest(BaseModel):
    variant_id: str
    fulfillment_option: str


@router.post("/calculate-total")
async def calculate_total(
    request: CalculateTotalRequest, session: AsyncSession = Depends(get_db)
) -> dict[str, float]:
    try:
        return await commerce_tools.calculate_total(request.variant_id, request.fulfillment_option, session=session)
    except NotFound as exc:
        raise _not_found(exc) from exc
