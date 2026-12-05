from decimal import Decimal
from pydantic import BaseModel, Field, ConfigDict

class CategoryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    slug: str = Field(min_length=1, max_length=180, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    description: str | None = None
    parent_id: str | None = None
    sort_order: int = 0
    is_active: bool = True

class CategoryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    slug: str | None = Field(default=None, min_length=1, max_length=180, pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
    description: str | None = None
    parent_id: str | None = None
    sort_order: int | None = None
    is_active: bool | None = None

class ProductCreate(BaseModel):
    name: str = Field(min_length=1, max_length=250)
    article: str | None = Field(default=None, max_length=80)
    description: str | None = None
    category_id: str | None = None
    retail_price: Decimal = Field(ge=0, max_digits=12, decimal_places=2)
    purchase_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    weight_grams: int | None = Field(default=None, gt=0, le=1000000)
    length_cm: Decimal | None = Field(default=None, gt=0, max_digits=8, decimal_places=2)
    width_cm: Decimal | None = Field(default=None, gt=0, max_digits=8, decimal_places=2)
    height_cm: Decimal | None = Field(default=None, gt=0, max_digits=8, decimal_places=2)
    currency: str = Field(default="RUB", min_length=3, max_length=3)
    is_active: bool = True

class ProductUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=250)
    article: str | None = Field(default=None, max_length=80)
    description: str | None = None
    category_id: str | None = None
    retail_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    purchase_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    weight_grams: int | None = Field(default=None, gt=0, le=1000000)
    length_cm: Decimal | None = Field(default=None, gt=0, max_digits=8, decimal_places=2)
    width_cm: Decimal | None = Field(default=None, gt=0, max_digits=8, decimal_places=2)
    height_cm: Decimal | None = Field(default=None, gt=0, max_digits=8, decimal_places=2)
    currency: str | None = Field(default=None, min_length=3, max_length=3)
    is_active: bool | None = None

class StockAdjustmentRequest(BaseModel):
    warehouse_id: str
    product_id: str
    quantity_delta: int = Field(ne=0)
    comment: str = Field(min_length=3, max_length=500)

class StaffCreateRequest(BaseModel):
    email: str | None = None
    phone: str | None = None
    password: str = Field(min_length=12, max_length=128)
    role_names: list[str] = Field(min_length=1)

class StaffRoleUpdateRequest(BaseModel):
    role_names: list[str] = Field(min_length=1)


class StaffStatusUpdateRequest(BaseModel):
    is_active: bool
