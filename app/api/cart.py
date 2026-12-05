import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import get_db
from app.api.deps import get_current_user
from app.models.entities import User, Cart, CartItem, Product
from app.schemas.checkout import CartItemCreate, CartItemUpdate
from app.services.orders import get_or_create_cart, cart_snapshot

router = APIRouter(prefix="/cart", tags=["cart"])

def parse_uuid(value: str):
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор")

@router.get("")
async def get_cart(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return await cart_snapshot(db, user.id)

@router.post("/items", status_code=status.HTTP_201_CREATED)
async def add_cart_item(payload: CartItemCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    product = await db.get(Product, parse_uuid(payload.product_id))
    if product is None or not product.is_active or product.is_archived:
        raise HTTPException(status_code=404, detail="Товар недоступен")
    cart = await get_or_create_cart(db, user.id)
    item = await db.scalar(select(CartItem).where(
        CartItem.cart_id == cart.id, CartItem.product_id == product.id
    ).with_for_update())
    if item is None:
        item = CartItem(cart_id=cart.id, product_id=product.id, quantity=payload.quantity)
        db.add(item)
    else:
        item.quantity += payload.quantity
        if item.quantity > 1000:
            raise HTTPException(status_code=422, detail="Превышено максимальное количество")
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Не удалось обновить корзину")
    return await cart_snapshot(db, user.id)

@router.patch("/items/{item_id}")
async def update_cart_item(item_id: str, payload: CartItemUpdate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    cart = await db.scalar(select(Cart).where(Cart.user_id == user.id))
    if cart is None:
        raise HTTPException(status_code=404, detail="Корзина не найдена")
    item = await db.scalar(select(CartItem).where(
        CartItem.id == parse_uuid(item_id), CartItem.cart_id == cart.id
    ).with_for_update())
    if item is None:
        raise HTTPException(status_code=404, detail="Позиция корзины не найдена")
    item.quantity = payload.quantity
    await db.commit()
    return await cart_snapshot(db, user.id)

@router.delete("/items/{item_id}", status_code=204)
async def remove_cart_item(item_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    cart = await db.scalar(select(Cart).where(Cart.user_id == user.id))
    if cart is None:
        raise HTTPException(status_code=404, detail="Корзина не найдена")
    item = await db.scalar(select(CartItem).where(
        CartItem.id == parse_uuid(item_id), CartItem.cart_id == cart.id
    ).with_for_update())
    if item is None:
        raise HTTPException(status_code=404, detail="Позиция корзины не найдена")
    await db.delete(item)
    await db.commit()
    return None

@router.delete("", status_code=204)
async def clear_cart(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    cart = await db.scalar(select(Cart).where(Cart.user_id == user.id))
    if cart is not None:
        items = (await db.execute(select(CartItem).where(CartItem.cart_id == cart.id))).scalars().all()
        for item in items:
            await db.delete(item)
        await db.commit()
    return None
