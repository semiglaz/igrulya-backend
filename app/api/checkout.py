from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_DOWN
import uuid
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import get_db
from app.api.deps import get_current_user
from app.models.entities import (
    User, Cart, CartItem, Product, Warehouse, StockBalance, StockReservation,
    Order, OrderItem, OrderStatus, PaymentStatus, OrderStatusHistory, AuditLog, PromoCode, PromoCodeUsage, AppSetting, Referral,
    LoyaltyAccount, BonusTransaction
)
from app.schemas.checkout import CheckoutRequest, PromoPreviewRequest
from app.services.orders import generate_order_number, RESERVATION_MINUTES
from app.services.shipping import normalize_provider
from app.services.phone import normalize_phone_number
from app.services.telegram_notifications import enqueue_order_event

router = APIRouter(prefix="/checkout", tags=["checkout"])


async def _ensure_referral_reward_released(db: AsyncSession, promo: PromoCode) -> None:
    if promo.source_referral_id is None:
        return
    referral = await db.get(Referral, promo.source_referral_id)
    if referral is None or referral.status != "completed":
        raise HTTPException(status_code=422, detail="Реферальный промокод станет доступен после завершения заказа приглашённого покупателя")

@router.post("/promo-preview")
async def promo_preview(payload: PromoPreviewRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    code = payload.promo_code.strip().upper()
    promo = await db.scalar(select(PromoCode).where(
        PromoCode.code == code,
        PromoCode.is_active.is_(True),
        PromoCode.used_order_id.is_(None),
        ((PromoCode.owner_user_id == user.id) | (PromoCode.owner_user_id.is_(None))),
    ))
    if promo is None:
        raise HTTPException(status_code=422, detail="Промокод недействителен или недоступен")
    await _ensure_referral_reward_released(db, promo)
    if promo.promo_type == "crm":
        used_by_user = await db.scalar(select(PromoCodeUsage.id).where(
            PromoCodeUsage.promo_code_id == promo.id, PromoCodeUsage.user_id == user.id
        ))
        if used_by_user:
            raise HTTPException(status_code=422, detail="Вы уже использовали этот промокод")
    now_utc = datetime.now(timezone.utc)
    if promo.starts_at is not None and promo.starts_at > now_utc:
        raise HTTPException(status_code=422, detail="Срок действия промокода ещё не начался")
    if promo.ends_at is not None and promo.ends_at < now_utc:
        raise HTTPException(status_code=422, detail="Срок действия промокода завершён")

    cart = await db.scalar(select(Cart).where(Cart.user_id == user.id))
    if cart is None:
        raise HTTPException(status_code=400, detail="Корзина пуста")
    rows = (await db.execute(select(CartItem, Product).join(Product, Product.id == CartItem.product_id).where(CartItem.cart_id == cart.id))).all()
    if not rows:
        raise HTTPException(status_code=400, detail="Корзина пуста")
    subtotal = Decimal("0.00")
    for cart_item, product in rows:
        if not product.is_active or product.is_archived:
            raise HTTPException(status_code=409, detail=f"Товар «{product.name}» больше недоступен")
        subtotal += (Decimal(product.retail_price) * cart_item.quantity).quantize(Decimal("0.01"))
    if promo.discount_type == "amount":
        discount = min(Decimal(promo.discount_percent), subtotal)
    else:
        discount = (subtotal * Decimal(promo.discount_percent) / Decimal("100")).quantize(Decimal("0.01"))
    discount = max(Decimal("0.00"), min(discount, subtotal)).quantize(Decimal("0.01"))
    total = (subtotal - discount).quantize(Decimal("0.01"))
    return {"promo_code": code, "discount_type": promo.discount_type, "discount_value": str(promo.discount_percent),
            "subtotal": str(subtotal), "discount_total": str(discount), "grand_total": str(total), "currency": "RUB",
            "message": "Промокод применён"}


@router.post("", status_code=status.HTTP_201_CREATED)
async def checkout(payload: CheckoutRequest, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    if not user.email or not user.is_email_verified:
        raise HTTPException(status_code=403, detail="Для оформления заказа подтвердите email в личном кабинете")
    if not (payload.email or user.email):
        raise HTTPException(status_code=422, detail="Укажите email для отправки кассового чека")
    has_pickup = bool(payload.delivery_point_code and payload.delivery_point_code.strip())
    delivery_provider = normalize_provider(payload.delivery_provider)
    if not has_pickup or not isinstance(payload.delivery_address, dict):
        raise HTTPException(status_code=422, detail="Выберите пункт выдачи на карте")
    pickup_snapshot = payload.delivery_address.get("pickup_point")
    if not isinstance(pickup_snapshot, dict):
        raise HTTPException(status_code=422, detail="Для доставки требуется выбранный ПВЗ")
    snapshot_code = str(pickup_snapshot.get("code") or "").strip()
    snapshot_provider = normalize_provider(str(pickup_snapshot.get("provider") or ""))
    if snapshot_code != payload.delivery_point_code.strip() or snapshot_provider != delivery_provider:
        raise HTTPException(status_code=422, detail="Код или служба выбранного ПВЗ не совпадает с заказом")

    cart = await db.scalar(select(Cart).where(Cart.user_id == user.id).with_for_update())
    if cart is None:
        raise HTTPException(status_code=400, detail="Корзина пуста")
    cart_rows = (await db.execute(
        select(CartItem, Product)
        .join(Product, Product.id == CartItem.product_id)
        .where(CartItem.cart_id == cart.id)
        .order_by(CartItem.product_id)
    )).all()
    if not cart_rows:
        raise HTTPException(status_code=400, detail="Корзина пуста")

    warehouses = (await db.execute(
        select(Warehouse).where(Warehouse.is_active.is_(True)).order_by(Warehouse.created_at)
    )).scalars().all()
    if len(warehouses) != 1:
        raise HTTPException(status_code=503, detail="Должен быть настроен ровно один активный склад")
    warehouse = warehouses[0]

    prepared, subtotal = [], Decimal("0.00")
    for cart_item, product in cart_rows:
        if not product.is_active or product.is_archived:
            raise HTTPException(status_code=409, detail=f"Товар «{product.name}» больше недоступен")
        balance = await db.scalar(select(StockBalance).where(
            StockBalance.warehouse_id == warehouse.id, StockBalance.product_id == product.id
        ).with_for_update())
        if balance is None:
            raise HTTPException(status_code=409, detail=f"Нет складского остатка товара «{product.name}»")
        available = balance.quantity - balance.reserved_quantity
        if available < cart_item.quantity:
            raise HTTPException(status_code=409, detail=f"Недостаточно товара «{product.name}». Доступно: {available}")
        line_total = (product.retail_price * cart_item.quantity).quantize(Decimal("0.01"))
        subtotal += line_total
        prepared.append((cart_item, product, balance, line_total))

    promo = None
    discount_total = Decimal("0.00")
    promo_code = payload.promo_code.strip().upper() if payload.promo_code else None
    if promo_code:
        promo = await db.scalar(select(PromoCode).where(
            PromoCode.code == promo_code,
            PromoCode.is_active.is_(True),
            PromoCode.used_order_id.is_(None),
            ((PromoCode.owner_user_id == user.id) | (PromoCode.owner_user_id.is_(None))),
        ).with_for_update())
        if promo is None:
            raise HTTPException(status_code=422, detail="Промокод недействителен, уже использован или принадлежит другому аккаунту")
        await _ensure_referral_reward_released(db, promo)
        if promo.promo_type == "crm":
            used_by_user = await db.scalar(select(PromoCodeUsage.id).where(
                PromoCodeUsage.promo_code_id == promo.id, PromoCodeUsage.user_id == user.id
            ))
            if used_by_user:
                raise HTTPException(status_code=422, detail="Вы уже использовали этот промокод")
        now_utc = datetime.now(timezone.utc)
        if promo.starts_at is not None and promo.starts_at > now_utc:
            raise HTTPException(status_code=422, detail="Срок действия промокода ещё не начался")
        if promo.ends_at is not None and promo.ends_at < now_utc:
            raise HTTPException(status_code=422, detail="Срок действия промокода завершён")
        if promo.discount_type == "amount":
            discount_total = min(Decimal(promo.discount_percent), subtotal)
        else:
            discount_total = (subtotal * promo.discount_percent / Decimal("100")).quantize(Decimal("0.01"))
        discount_total = max(Decimal("0.00"), min(discount_total, subtotal))

    try:
        normalized_phone = normalize_phone_number(payload.phone)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not normalized_phone:
        raise HTTPException(status_code=422, detail="Укажите корректный телефон")

    # Условия программы фиксируют единый кешбэк 5%; CRM-настройка не влияет на расчёт.
    cashback_rate_snapshot = Decimal("5.00")

    # Бонусы применяются дополнительно к одному промокоду, но не более 99%
    # суммы товаров после скидки по промокоду. Доставка в текущей модели бесплатная.
    promo_adjusted_total = (subtotal - discount_total).quantize(Decimal("0.01"))
    requested_bonus = Decimal(payload.bonus_amount or 0).quantize(Decimal("0.01"))
    if requested_bonus < 0:
        raise HTTPException(status_code=422, detail="Сумма списания бонусов не может быть отрицательной")
    bonus_spent = Decimal("0.00")
    if requested_bonus > 0:
        account = await db.scalar(select(LoyaltyAccount).where(
            LoyaltyAccount.user_id == user.id
        ).with_for_update())
        available_bonus = Decimal(account.balance) if account else Decimal("0.00")
        max_bonus = (promo_adjusted_total * Decimal("0.99")).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
        if requested_bonus > available_bonus:
            raise HTTPException(status_code=409, detail=f"Недостаточно бонусов. Доступно: {available_bonus:.2f}")
        if requested_bonus > max_bonus:
            raise HTTPException(status_code=422, detail=f"Можно списать не более {max_bonus:.2f} бонусов")
        bonus_spent = requested_bonus
    grand_total = (promo_adjusted_total - bonus_spent).quantize(Decimal("0.01"))
    now = datetime.now(timezone.utc)
    expires_at = now + timedelta(minutes=RESERVATION_MINUTES)
    order = Order(
        order_number=generate_order_number(), user_id=user.id,
        status=OrderStatus.AWAITING_PAYMENT, payment_status=PaymentStatus.PENDING,
        subtotal=subtotal, discount_total=discount_total, bonus_spent_total=bonus_spent,
        cashback_rate_snapshot=cashback_rate_snapshot,
        # Launch policy: delivery is free for the customer. The amount is server-controlled.
        delivery_total=Decimal("0.00"), grand_total=grand_total, currency="RUB",
        customer_name_snapshot=payload.recipient_name,
        customer_phone_snapshot=normalized_phone or payload.phone,
        customer_email_snapshot=payload.email or user.email,
        delivery_provider=delivery_provider,
        delivery_point_code_snapshot=payload.delivery_point_code,
        delivery_address_snapshot=payload.delivery_address,
        promo_code_snapshot=promo_code,
        reserve_expires_at=expires_at,
    )
    db.add(order)
    await db.flush()
    if bonus_spent > 0:
        # Повторный checkout не может списать одни и те же бонусы: баланс блокируется выше.
        account = await db.scalar(select(LoyaltyAccount).where(
            LoyaltyAccount.user_id == user.id
        ).with_for_update())
        if account is None or Decimal(account.balance) < bonus_spent:
            raise HTTPException(status_code=409, detail="Недостаточно бонусов")
        account.balance = Decimal(account.balance) - bonus_spent
        db.add(BonusTransaction(
            account_id=account.id, transaction_type="bonus_spend", amount=-bonus_spent,
            idempotency_key=f"order-bonus-spend:{order.id}", source_type="order", source_id=order.id,
        ))
    if promo is not None:
        if promo.promo_type == "crm":
            db.add(PromoCodeUsage(promo_code_id=promo.id, user_id=user.id, order_id=order.id))
        else:
            promo.used_order_id = order.id
    for cart_item, product, balance, line_total in prepared:
        balance.reserved_quantity += cart_item.quantity
        db.add(OrderItem(
            order_id=order.id, product_id=product.id,
            product_name_snapshot=product.name, article_snapshot=product.article,
            unit_price=product.retail_price, quantity=cart_item.quantity, line_total=line_total,
        ))
        db.add(StockReservation(
            order_id=order.id, warehouse_id=warehouse.id, product_id=product.id,
            quantity=cart_item.quantity, status="active", expires_at=expires_at,
        ))
        await db.delete(cart_item)
    db.add(OrderStatusHistory(
        order_id=order.id, old_status=None, new_status=OrderStatus.AWAITING_PAYMENT.value,
        comment="Заказ оформлен; товар зарезервирован на 30 минут",
    ))
    db.add(AuditLog(actor_user_id=user.id, action="order.created", entity_type="order", entity_id=order.id,
                    details={"order_number": order.order_number, "grand_total": str(order.grand_total), "currency": order.currency}))
    await db.flush()
    await enqueue_order_event(db, order, "order.created")
    await db.commit()
    await db.refresh(order)
    return {
        "order_id": str(order.id), "order_number": order.order_number,
        "status": order.status.value, "payment_status": order.payment_status.value,
        "subtotal": str(order.subtotal), "delivery_total": str(order.delivery_total),
        "grand_total": str(order.grand_total), "currency": order.currency,
        "reservation_expires_at": expires_at.isoformat(),
        "reservation_minutes": RESERVATION_MINUTES,
        "discount_total": str(order.discount_total), "bonus_spent_total": str(order.bonus_spent_total),
        "promo_code": order.promo_code_snapshot,
        "message": "Заказ создан. Доставка бесплатная. Товар зарезервирован на 30 минут. Перейдите к созданию платежа.",
    }

@router.get("/orders/{order_id}")
async def get_order(order_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        parsed_id = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == parsed_id, Order.user_id == user.id))
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    lines = (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
    return {
        "id": str(order.id), "order_number": order.order_number,
        "status": order.status.value, "payment_status": order.payment_status.value,
        "subtotal": str(order.subtotal), "discount_total": str(order.discount_total),
        "bonus_spent_total": str(order.bonus_spent_total), "grand_total": str(order.grand_total),
        "currency": order.currency,
        "reservation_expires_at": order.reserve_expires_at.isoformat() if order.reserve_expires_at else None,
        "items": [{
            "product_id": str(line.product_id) if line.product_id else None,
            "name": line.product_name_snapshot, "article": line.article_snapshot,
            "unit_price": str(line.unit_price), "quantity": line.quantity,
            "line_total": str(line.line_total),
        } for line in lines],
    }
