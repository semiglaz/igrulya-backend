from decimal import Decimal
from pydantic import BaseModel, Field

class CartItemCreate(BaseModel):
    product_id: str
    quantity: int = Field(ge=1, le=1000)

class CartItemUpdate(BaseModel):
    quantity: int = Field(ge=1, le=1000)

class CheckoutRequest(BaseModel):
    recipient_name: str = Field(min_length=2, max_length=200)
    phone: str = Field(min_length=7, max_length=32)
    email: str | None = Field(default=None, max_length=320)
    delivery_provider: str = Field(min_length=2, max_length=40)
    delivery_point_code: str | None = Field(default=None, max_length=100)
    delivery_address: dict | None = None
    customer_comment: str | None = Field(default=None, max_length=1000)
    promo_code: str | None = Field(default=None, max_length=40)
    bonus_amount: Decimal = Field(default=Decimal("0.00"), ge=0, max_digits=12, decimal_places=2)


class PromoPreviewRequest(BaseModel):
    promo_code: str = Field(min_length=1, max_length=40)
