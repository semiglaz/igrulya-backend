from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.db import get_db
from app.models.entities import Category, Product, ProductImage, ProductReview, User
from app.schemas.catalog import CategoryResponse, ProductResponse, ProductImageResponse, ProductPage
from app.core.config import settings
from app.services.pricing import calculate_discount_percent
from urllib.parse import quote

router = APIRouter(prefix="/catalog", tags=["catalog"])

@router.get("/categories", response_model=list[CategoryResponse])
async def list_categories(db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Category).where(Category.is_active.is_(True)).order_by(Category.sort_order, Category.name)
    )
    return [
        CategoryResponse(
            id=str(c.id), name=c.name, slug=c.slug, description=c.description,
            parent_id=str(c.parent_id) if c.parent_id else None
        ) for c in result.scalars().all()
    ]

def image_public_url(object_key: str) -> str:
    return f"{settings.api_public_base_url.rstrip('/')}/media/{quote(object_key, safe='/')}"


def product_to_schema(product: Product) -> ProductResponse:
    return ProductResponse(
        id=str(product.id),
        name=product.name,
        article=product.article,
        description=product.description,
        retail_price=product.retail_price,
        old_price=product.old_price,
        discount_percent=calculate_discount_percent(product.old_price, product.retail_price),
        currency=product.currency,
        category_id=str(product.category_id) if product.category_id else None,
        images=[
            ProductImageResponse(
                object_key=image.object_key,
                image_url=image_public_url(image.object_key),
                alt_text=image.alt_text,
                sort_order=image.sort_order,
                content_type=image.content_type
            )
            for image in sorted(product.images, key=lambda x: x.sort_order)
        ],
    )

@router.get("/products", response_model=ProductPage)
async def list_products(
    q: str | None = Query(default=None, max_length=120),
    category_id: str | None = None,
    min_price: float | None = Query(default=None, ge=0),
    max_price: float | None = Query(default=None, ge=0),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    if min_price is not None and max_price is not None and min_price > max_price:
        raise HTTPException(status_code=422, detail="min_price не может быть больше max_price")

    conditions = [
        Product.is_active.is_(True),
        Product.is_archived.is_(False),
    ]
    if q:
        pattern = f"%{q.strip()}%"
        conditions.append(or_(Product.name.ilike(pattern), Product.article.ilike(pattern)))
    if category_id:
        conditions.append(Product.category_id == category_id)
    if min_price is not None:
        conditions.append(Product.retail_price >= min_price)
    if max_price is not None:
        conditions.append(Product.retail_price <= max_price)

    total_result = await db.execute(select(func.count(Product.id)).where(*conditions))
    total = total_result.scalar_one()
    result = await db.execute(
        select(Product)
        .options(selectinload(Product.images))
        .where(*conditions)
        .order_by(Product.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    items = [product_to_schema(p) for p in result.scalars().all()]
    return ProductPage(items=items, page=page, page_size=page_size, total=total)

@router.get("/products/{product_id}", response_model=ProductResponse)
async def get_product(product_id: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(Product)
        .options(selectinload(Product.images))
        .where(
            Product.id == product_id,
            Product.is_active.is_(True),
            Product.is_archived.is_(False),
        )
    )
    product = result.scalar_one_or_none()
    if product is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    return product_to_schema(product)


@router.get("/products/{product_id}/reviews")
async def list_product_reviews(
    product_id: str,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    product = await db.get(Product, product_id)
    if product is None or not product.is_active or product.is_archived:
        raise HTTPException(status_code=404, detail="Товар не найден")
    total = await db.scalar(select(func.count(ProductReview.id)).where(ProductReview.product_id == product.id, ProductReview.moderation_status == "published")) or 0
    average = await db.scalar(select(func.avg(ProductReview.rating)).where(ProductReview.product_id == product.id, ProductReview.moderation_status == "published"))
    rows = (await db.execute(
        select(ProductReview, User.email, User.phone)
        .join(User, User.id == ProductReview.user_id)
        .where(ProductReview.product_id == product.id, ProductReview.moderation_status == "published")
        .order_by(ProductReview.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).all()
    return {
        "total": int(total), "average_rating": round(float(average), 2) if average is not None else None,
        "items": [{
            "id": str(review.id), "rating": review.rating, "text": review.text,
            "author": (review.public_display_name or "Покупатель") if (review.publication_consent or {}).get("display_name") else "Покупатель",
            "created_at": review.created_at.isoformat(),
            "media": [m for m in (review.media or []) if (review.publication_consent or {}).get("photos" if m.get("type") == "image" else "videos")],
            "text": review.text if (review.publication_consent or {}).get("review_text") else "Автор ограничил публикацию текста отзыва.",
            "verified_purchase": True,
        } for review, email, phone in rows]
    }
