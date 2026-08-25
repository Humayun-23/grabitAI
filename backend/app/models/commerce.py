"""SQLAlchemy 2.0 ORM models mirroring app/schemas/commerce.py."""

from sqlalchemy import Boolean, Float, ForeignKey, Integer, Numeric, String, Text
from sqlalchemy.dialects.postgresql import JSON
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base


class MerchantModel(Base):
    __tablename__ = "merchants"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(255))
    verified: Mapped[bool] = mapped_column(Boolean, default=False)
    reliability_score: Mapped[float] = mapped_column(Float)
    return_policy_summary: Mapped[str] = mapped_column(Text, default="")
    avg_fulfillment_days: Mapped[int | None] = mapped_column(Integer, nullable=True)


class ProductModel(Base):
    __tablename__ = "products"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    merchant_id: Mapped[str] = mapped_column(ForeignKey("merchants.id"), index=True)
    name: Mapped[str] = mapped_column(String(255))
    description: Mapped[str] = mapped_column(Text, default="")
    category: Mapped[str] = mapped_column(String(64), index=True)
    base_price: Mapped[float] = mapped_column(Numeric(12, 2))
    currency: Mapped[str] = mapped_column(String(8), default="INR")
    images: Mapped[list] = mapped_column(JSON, default=list)
    extensions: Mapped[dict] = mapped_column(JSON, default=dict)
    accessory_for_categories: Mapped[list] = mapped_column(JSON, default=list)
    provenance: Mapped[dict] = mapped_column(JSON, default=dict)


class VariantModel(Base):
    __tablename__ = "variants"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), index=True)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict)
    price_delta: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
    stock_qty: Mapped[int] = mapped_column(Integer, default=0)
    restock_eta: Mapped[str | None] = mapped_column(String(32), nullable=True)


class PolicyModel(Base):
    __tablename__ = "policies"

    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), primary_key=True)
    return_window_days: Mapped[int] = mapped_column(Integer, default=0)
    refund_type: Mapped[str] = mapped_column(String(16), default="none")
    cancellation_allowed: Mapped[bool] = mapped_column(Boolean, default=False)


class FulfillmentOptionModel(Base):
    __tablename__ = "fulfillment_options"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    product_id: Mapped[str] = mapped_column(ForeignKey("products.id"), index=True)
    method: Mapped[str] = mapped_column(String(64))
    eta_days: Mapped[float] = mapped_column(Float)
    cost: Mapped[float] = mapped_column(Numeric(12, 2), default=0)
