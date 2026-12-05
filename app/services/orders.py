from datetime import datetime, timedelta, timezone
from decimal import Decimal
import secrets
import string
import uuid
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession
from urllib.parse import quote
from app.core.config import settings
from app.models.entities import (
    Cart, CartItem, Product, StockBalance, StockReservation,
    Order, OrderStatus, PaymentStatus, OrderStatusHistory, ProductImage
)

RESERVATION_MINUTES = 30

def generate_order_number() -> str:
    alphabet = string.ascii_uppercase + string.digits
    return "IG-" + "".join(secrets.choice(alphabet) for _ in range(10))

async def get_or_create_cart(db: AsyncSession, user_id: uuid.UUID) -> Cart:
    cart = await db.scalar(select(Cart).where(Cart.user_id == user_id).with_for_update())
    if cart is None:
        cart = Cart(user_id=user_id)
        db.add(cart)
        await db.flush()
    return cart

async def cart_snapshot(db: AsyncSession, user_id: uuid.UUID) -> dict:
    cart = await db.scalar(select(Cart).where(Cart.user_id == user_id))
    if cart is None:
        return {"items": [], "items_count": 0, "subtotal": "0.00", "currency": "RUB"}
    rows = (await db.execute(
        select(CartItem, Product)
        .join(Product, Product.id == CartItem.product_id)
        .where(CartItem.cart_id == cart.id)
        .order_by(CartItem.created_at)
    )).all()
    archived_item_ids = [cart_item.id for cart_item, product in rows if product.is_archived]
    if archived_item_ids:
        await db.execute(delete(CartItem).where(CartItem.id.in_(archived_item_ids)))
        await db.commit()
        rows = [(cart_item, product) for cart_item, product in rows if not product.is_archived]
    product_ids = [product.id for _, product in rows]
    image_rows = []
    if product_ids:
        image_rows = (await db.execute(
            select(ProductImage).where(ProductImage.product_id.in_(product_ids))
            .order_by(ProductImage.sort_order, ProductImage.created_at)
        )).scalars().all()
    first_image_by_product = {}
    for image in image_rows:
        first_image_by_product.setdefault(image.product_id, image)
    items, subtotal, count = [], Decimal("0.00"), 0
    for cart_item, product in rows:
        first_image = first_image_by_product.get(product.id)
        available = await db.scalar(
            select(StockBalance.quantity - StockBalance.reserved_quantity)
            .where(StockBalance.product_id == product.id)
        )
        available = int(available or 0)
        line_total = product.retail_price * cart_item.quantity
        subtotal += line_total
        count += cart_item.quantity
        items.append({
            "cart_item_id": str(cart_item.id), "product_id": str(product.id),
            "name": product.name, "article": product.article,
            "is_archived": bool(product.is_archived),
            "image_object_key": first_image.object_key if first_image else None,
            "image_url": (f"{settings.api_public_base_url.rstrip('/')}/media/{quote(first_image.object_key, safe='/')}" if first_image else None),
            "image_content_type": first_image.content_type if first_image else None,
            "image_alt_text": first_image.alt_text if first_image else None,
            "unit_price": str(product.retail_price), "quantity": cart_item.quantity,
            "line_total": str(line_total), "available_quantity": available,
            "is_available": product.is_active and not product.is_archived and available >= cart_item.quantity,
        })
    return {"items": items, "items_count": count, "subtotal": str(subtotal), "currency": "RUB"}

async def expire_reservations(db: AsyncSession, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    expired = (await db.execute(
        select(StockReservation)
        .where(StockReservation.status == "active", StockReservation.expires_at <= now)
        .order_by(StockReservation.expires_at)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    released_count = 0
    for reservation in expired:
        order = await db.scalar(select(Order).where(Order.id == reservation.order_id).with_for_update())
        if order is None or order.payment_status != PaymentStatus.PENDING or order.status in {
            OrderStatus.CANCELLED, OrderStatus.COMPLETED, OrderStatus.SHIPPED
        }:
            continue
        balance = await db.scalar(select(StockBalance).where(
            StockBalance.warehouse_id == reservation.warehouse_id,
            StockBalance.product_id == reservation.product_id
        ).with_for_update())
        if balance is not None:
            balance.reserved_quantity = max(0, balance.reserved_quantity - reservation.quantity)
        reservation.status = "expired"
        reservation.released_at = now
        other_active = await db.scalar(select(StockReservation.id).where(
            StockReservation.order_id == order.id,
            StockReservation.status == "active",
            StockReservation.id != reservation.id
        ).limit(1))
        if other_active is None:
            order.status = OrderStatus.CANCELLED
            db.add(OrderStatusHistory(
                order_id=order.id,
                old_status=OrderStatus.AWAITING_PAYMENT.value,
                new_status=OrderStatus.CANCELLED.value,
                comment="Автоматическая отмена: истёк срок резерва неоплаченного заказа",
            ))
        released_count += 1
    await db.commit()
    return released_count
