from decimal import Decimal
from pydantic import BaseModel, ConfigDict

class CategoryResponse(BaseModel):
    id: str
    name: str
    slug: str
    description: str | None
    parent_id: str | None

class ProductImageResponse(BaseModel):
    object_key: str
    image_url: str | None = None
    alt_text: str | None
    sort_order: int
    content_type: str | None = None

class ProductResponse(BaseModel):
    id: str
    name: str
    article: str | None
    description: str | None
    retail_price: Decimal
    old_price: Decimal | None = None
    discount_percent: int | None = None
    currency: str
    category_id: str | None
    images: list[ProductImageResponse] = []

class ProductPage(BaseModel):
    items: list[ProductResponse]
    page: int
    page_size: int
    total: int
