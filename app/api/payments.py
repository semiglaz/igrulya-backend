from datetime import datetime, timedelta, timezone
from decimal import Decimal
import uuid
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import get_db, SessionLocal
from app.api.deps import get_current_user
from app.api.admin_deps import require_permission
from app.models.entities import (
    User, Order, OrderStatus, Payment, PaymentStatus, PaymentEvent, AuditLog,
    StockReservation, StockBalance, OrderStatusHistory, Refund, OrderItem, FiscalReceipt
)
from app.core.config import settings
from app.services.yookassa import YooKassaClient
from app.services.telegram_notifications import enqueue_order_event
from app.services.yookassa_receipts import build_payment_receipt, build_partial_refund_receipt
from app.services.loyalty import reverse_order_cashback
from app.services.automatic_refunds import auto_refund_cancelled_order_payment
from app.services.order_status_policy import (
    AUTO_EXPIRY_CANCELLATION_COMMENT, can_restore_late_reservation,
    is_manually_cancelled,
)
from app.services.carrier_dispatch import enqueue_paid_order_dispatch, dispatch_paid_order
from app.services.rate_limiter import enforce_rate_limit

router = APIRouter(prefix="/payments", tags=["payments"])


async def _dispatch_paid_order_background(order_id: str) -> None:
    """Dispatch after the payment response is sent; the DB task remains retryable."""
    try:
        async with SessionLocal() as session:
            await dispatch_paid_order(session, order_id)
    except Exception:
        import logging
        logging.getLogger(__name__).exception(
            "Background carrier dispatch failed for paid order %s", order_id
        )

@router.post("/orders/{order_id}")
async def create_order_payment(
    order_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        parsed_id = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")

    order = await db.scalar(
        select(Order).where(Order.id == parsed_id, Order.user_id == user.id).with_for_update()
    )
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.payment_status == PaymentStatus.SUCCEEDED:
        raise HTTPException(status_code=409, detail="Заказ уже оплачен")
    if order.status != OrderStatus.AWAITING_PAYMENT:
        raise HTTPException(status_code=409, detail="Заказ не ожидает оплаты")
    now = datetime.now(timezone.utc)
    if order.reserve_expires_at is None or order.reserve_expires_at <= now:
        raise HTTPException(status_code=409, detail="Срок резерва истёк. Оформите новый заказ")

    existing = await db.scalar(
        select(Payment).where(Payment.order_id == order.id, Payment.status == PaymentStatus.PENDING)
        .order_by(Payment.created_at.desc())
    )
    if existing and existing.confirmation_url:
        return {
            "payment_id": existing.provider_payment_id,
            "confirmation_url": existing.confirmation_url,
            "status": existing.status.value,
            "reused": True,
        }

    if settings.yookassa_receipts_enabled:
        receipt_email = order.customer_email_snapshot or user.email
        if not receipt_email:
            raise HTTPException(
                status_code=422,
                detail="Для отправки кассового чека укажите email в профиле или при оформлении заказа",
            )
        order_items = (await db.execute(
            select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)
        )).scalars().all()
        try:
            receipt_payload = build_payment_receipt(order, order_items, receipt_email)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc))
    else:
        receipt_payload = None

    local_payment_id = uuid.uuid4()
    idempotency_key = str(uuid.uuid4())
    client = YooKassaClient()
    # Return the buyer to the configured storefront and carry the order UUID
    # so the result page can poll the payment status.
    return_parts = urlsplit(settings.yookassa_return_url)
    return_query = dict(parse_qsl(return_parts.query, keep_blank_values=True))
    return_query["order_id"] = str(order.id)
    payment_return_url = urlunsplit((
        return_parts.scheme, return_parts.netloc, return_parts.path,
        urlencode(return_query), return_parts.fragment,
    ))
    provider_payment = await client.create_payment(
        amount=order.grand_total,
        currency=order.currency,
        description=f"Оплата заказа {order.order_number}",
        return_url=payment_return_url,
        idempotence_key=idempotency_key,
        order_id=str(order.id),
        order_number=order.order_number,
        receipt=receipt_payload,
    )
    confirmation_url = (provider_payment.get("confirmation") or {}).get("confirmation_url")
    provider_id = provider_payment.get("id")
    if not provider_id or not confirmation_url:
        raise HTTPException(status_code=502, detail="ЮKassa вернула неполный ответ на создание платежа")

    payment = Payment(
        id=local_payment_id,
        order_id=order.id,
        provider="yookassa",
        provider_payment_id=provider_id,
        idempotency_key=idempotency_key,
        status=PaymentStatus.PENDING,
        amount=order.grand_total,
        currency=order.currency,
        confirmation_url=confirmation_url,
        raw_response=provider_payment,
    )
    db.add(payment)
    # Ensure the parent payment row is inserted before its fiscal receipt.
    await db.flush()
    if receipt_payload is not None:
        db.add(FiscalReceipt(
            payment_id=payment.id,
            provider="yookassa",
            receipt_type="income",
            status=provider_payment.get("receipt_registration", "pending"),
            payload={"receipt_request": receipt_payload, "payment_response": provider_payment},
        ))
    await db.commit()
    return {
        "payment_id": provider_id,
        "confirmation_url": confirmation_url,
        "status": "pending",
        "reused": False,
    }

@router.post("/yookassa/webhook")
async def yookassa_webhook(
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    payload = await request.json()
    event_name = payload.get("event")
    object_data = payload.get("object") or {}
    provider_payment_id = object_data.get("id")
    if not event_name or not provider_payment_id:
        raise HTTPException(status_code=400, detail="Некорректное уведомление")

    client = YooKassaClient()
    if event_name in ("refund.succeeded", "refund.canceled"):
        provider_refund = await client.get_refund(provider_payment_id)
        refund = await db.scalar(
            select(Refund).where(Refund.provider_refund_id == provider_payment_id).with_for_update()
        )
        if refund is None:
            raise HTTPException(status_code=404, detail="Локальный возврат не найден")
        payment = await db.scalar(select(Payment).where(Payment.id == refund.payment_id).with_for_update())
        if payment is None:
            raise HTTPException(status_code=404, detail="Платёж возврата не найден")
        provider_amount = (provider_refund.get("amount") or {}).get("value")
        provider_payment_id_check = provider_refund.get("payment_id")
        if provider_amount is None or Decimal(str(provider_amount)) != refund.amount or provider_payment_id_check != payment.provider_payment_id:
            raise HTTPException(status_code=409, detail="Сумма или исходный платёж возврата не совпадает")
        event_key = f"refund:{provider_payment_id}:{event_name}"
        duplicate = await db.scalar(select(PaymentEvent.id).where(PaymentEvent.provider_event_id == event_key))
        if duplicate:
            return {"status": "accepted", "duplicate": True}
        refund.status = provider_refund.get("status", refund.status)
        refund.raw_response = provider_refund
        refund_receipt_status = provider_refund.get("receipt_registration")
        if refund_receipt_status:
            refund_receipts = (await db.execute(select(FiscalReceipt).where(
                FiscalReceipt.payment_id == payment.id,
                FiscalReceipt.receipt_type == "income_return",
            ).with_for_update())).scalars().all()
            fiscal_receipt = next((row for row in refund_receipts
                                   if (row.payload or {}).get("refund_id") == provider_payment_id), None)
            if fiscal_receipt is None:
                db.add(FiscalReceipt(
                    payment_id=payment.id, provider="yookassa", receipt_type="income_return",
                    status=refund_receipt_status,
                    payload={"refund_id": provider_payment_id, "refund_response": provider_refund},
                ))
            else:
                fiscal_receipt.status = refund_receipt_status
                fiscal_receipt.payload = {**(fiscal_receipt.payload or {}), "refund_response": provider_refund}
        if refund.status == "succeeded":
            from sqlalchemy import func
            total = await db.scalar(select(func.coalesce(func.sum(Refund.amount), 0)).where(
                Refund.payment_id == payment.id, Refund.status == "succeeded"
            ))
            payment.status = PaymentStatus.REFUNDED if Decimal(str(total or 0)) >= payment.amount else PaymentStatus.PARTIALLY_REFUNDED
            refund_order = await db.scalar(select(Order).where(Order.id == payment.order_id).with_for_update())
            if refund_order is not None:
                refund_order.payment_status = payment.status
            await reverse_order_cashback(db, payment, refund)
        elif refund.status == "canceled":
            # A canceled refund no longer consumes the refundable balance.
            pass
        db.add(PaymentEvent(
            payment_id=payment.id,
            provider_event_id=event_key,
            event_type=event_name,
            payload=payload,
            processed_at=datetime.now(timezone.utc),
        ))
        await db.commit()
        return {"status": "accepted", "duplicate": False}

    # Do not trust the webhook body as proof of payment. Fetch current state from YooKassa.
    provider_payment = await client.get_payment(provider_payment_id)

    payment = await db.scalar(
        select(Payment).where(Payment.provider_payment_id == provider_payment_id).with_for_update()
    )
    if payment is None:
        # Unknown notifications are acknowledged only after being logged by provider retry
        # policy; return 404 so integration issues are visible.
        raise HTTPException(status_code=404, detail="Локальный платёж не найден")

    provider_amount = (provider_payment.get("amount") or {}).get("value")
    provider_currency = (provider_payment.get("amount") or {}).get("currency")
    if provider_amount is None or Decimal(str(provider_amount)) != payment.amount or provider_currency != payment.currency:
        raise HTTPException(status_code=409, detail="Сумма или валюта платежа не совпадает")

    event_key = f"{provider_payment_id}:{event_name}"
    duplicate = await db.scalar(select(PaymentEvent.id).where(PaymentEvent.provider_event_id == event_key))

    order = await db.scalar(select(Order).where(Order.id == payment.order_id).with_for_update())
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ платежа не найден")

    provider_status = provider_payment.get("status")
    if duplicate:
        # A previous return check may have recorded the event before a refund
        # could be started. Retry the idempotent refund recovery for cancelled orders.
        if provider_status == "succeeded" and order.status == OrderStatus.CANCELLED:
            await auto_refund_cancelled_order_payment(
                db, order, payment,
                reason=f"Автоматический возврат: заказ {order.order_number} отменён до подтверждения оплаты",
            )
        # Also heal paid orders from the period before automatic dispatch was enabled.
        if (provider_status == "succeeded" and order.payment_status == PaymentStatus.SUCCEEDED
                and order.status not in (OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK, OrderStatus.COMPLETED)):
            await enqueue_paid_order_dispatch(db, order)
            await db.commit()
            background_tasks.add_task(_dispatch_paid_order_background, str(order.id))
        return {"status": "accepted", "duplicate": True}
    if provider_status == "succeeded":
        payment.status = PaymentStatus.SUCCEEDED
        order.payment_status = PaymentStatus.SUCCEEDED
        db.add(AuditLog(actor_user_id=None, action="payment.succeeded", entity_type="payment", entity_id=payment.id,
                        details={"order_id": str(order.id), "order_number": order.order_number,
                                 "amount": str(payment.amount), "currency": payment.currency, "provider": payment.provider}))
        now = datetime.now(timezone.utc)
        old_order_status = order.status.value
        reservations = (await db.execute(
            select(StockReservation).where(
                StockReservation.order_id == order.id,
                StockReservation.status.in_(["active", "expired"]),
            ).with_for_update()
        )).scalars().all()
        order_items = (await db.execute(
            select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)
        )).scalars().all()

        # An order canceled by the expiry worker may be restored if every item is
        # still available. A manually canceled order is not silently resurrected.
        auto_expiry_cancel = False
        if order.status == OrderStatus.CANCELLED:
            latest_history = await db.scalar(
                select(OrderStatusHistory)
                .where(OrderStatusHistory.order_id == order.id)
                .order_by(OrderStatusHistory.created_at.desc())
                .limit(1)
            )
            auto_expiry_cancel = bool(
                latest_history and latest_history.comment == AUTO_EXPIRY_CANCELLATION_COMMENT
            )
        manually_cancelled = order.status == OrderStatus.CANCELLED and not auto_expiry_cancel
        eligible_for_restore = order.status == OrderStatus.AWAITING_PAYMENT or auto_expiry_cancel

        reservations_by_product = {r.product_id: r for r in reservations}
        balances_by_product = {}
        # A late YooKassa success must never resurrect a customer/admin-cancelled
        # order. Keep it cancelled and flag that the successful payment needs review/refund.
        can_restore = bool(order_items) and eligible_for_restore and len(reservations_by_product) == len(order_items)
        if manually_cancelled:
            can_restore = False
            late_payment_comment = "Оплата прошла после ручной отмены заказа; заказ оставлен отменённым, требуется оформить возврат"
        elif can_restore:
            for item in order_items:
                reservation = reservations_by_product.get(item.product_id)
                if reservation is None or reservation.quantity != item.quantity:
                    can_restore = False
                    break
                balance = await db.scalar(select(StockBalance).where(
                    StockBalance.warehouse_id == reservation.warehouse_id,
                    StockBalance.product_id == reservation.product_id,
                ).with_for_update())
                if balance is None or not can_restore_late_reservation(
                    stock_quantity=balance.quantity,
                    reserved_quantity=balance.reserved_quantity,
                    reservation_quantity=reservation.quantity,
                    order_quantity=item.quantity,
                    reservation_released=reservation.released_at is not None,
                ):
                    can_restore = False
                    break
                balances_by_product[item.product_id] = balance

        if can_restore:
            for reservation in reservations:
                balance = balances_by_product[reservation.product_id]
                # The expiry worker marks released_at when it decrements the stock
                # reservation. Reclaim only reservations that were actually released.
                if reservation.released_at is not None:
                    balance.reserved_quantity += reservation.quantity
                reservation.status = "confirmed"
                reservation.released_at = None
            order.status = OrderStatus.PAID
            late_payment_comment = "Оплата подтверждена ЮKassa после истечения резерва; заказ восстановлен, товар повторно зарезервирован"
        elif manually_cancelled:
            # Cancellation already released stock before handover. Do not change
            # the cancelled status to WAITING_RESTOCK when a payment webhook arrives late.
            order.status = OrderStatus.CANCELLED
        else:
            # Keep the successful payment. Do not auto-refund. Release any stale
            # reservations still counted in stock, then flag manual restock handling.
            for reservation in reservations:
                balance = balances_by_product.get(reservation.product_id)
                if balance is None:
                    balance = await db.scalar(select(StockBalance).where(
                        StockBalance.warehouse_id == reservation.warehouse_id,
                        StockBalance.product_id == reservation.product_id,
                    ).with_for_update())
                if balance is not None and reservation.released_at is None:
                    balance.reserved_quantity = max(0, balance.reserved_quantity - reservation.quantity)
                reservation.status = "expired"
                reservation.released_at = now
            order.status = OrderStatus.WAITING_RESTOCK
            late_payment_comment = "Оплата подтверждена ЮKassa, но заказ нельзя автоматически восстановить: требуется проверка наличия товара или отмены"
        db.add(OrderStatusHistory(
            order_id=order.id,
            old_status=old_order_status,
            new_status=order.status.value,
            comment=late_payment_comment if order.status == OrderStatus.WAITING_RESTOCK or old_order_status != OrderStatus.AWAITING_PAYMENT else "Оплата подтверждена ЮKassa",
        ))
    elif provider_status == "canceled":
        payment.status = PaymentStatus.CANCELED
        if order.payment_status != PaymentStatus.SUCCEEDED:
            order.payment_status = PaymentStatus.CANCELED
            await enqueue_order_event(db, order, "payment.canceled")

    payment.raw_response = provider_payment
    receipt_status = provider_payment.get("receipt_registration")
    if receipt_status:
        fiscal_receipt = await db.scalar(select(FiscalReceipt).where(
            FiscalReceipt.payment_id == payment.id,
            FiscalReceipt.receipt_type == "income",
        ).with_for_update())
        if fiscal_receipt is None:
            fiscal_receipt = FiscalReceipt(
                payment_id=payment.id, provider="yookassa", receipt_type="income",
                status=receipt_status, payload={"payment_response": provider_payment},
            )
            db.add(fiscal_receipt)
        else:
            fiscal_receipt.status = receipt_status
            fiscal_receipt.payload = {**(fiscal_receipt.payload or {}), "payment_response": provider_payment}
    db.add(PaymentEvent(
        payment_id=payment.id,
        provider_event_id=event_key,
        event_type=event_name,
        payload=payload,
        processed_at=datetime.now(timezone.utc),
    ))
    if provider_status == "succeeded" and order.status == OrderStatus.CANCELLED:
        await auto_refund_cancelled_order_payment(
            db, order, payment,
            reason=f"Автоматический возврат: заказ {order.order_number} отменён до подтверждения оплаты",
        )
    dispatch_result = None
    if provider_status == "succeeded" and order.payment_status == PaymentStatus.SUCCEEDED:
        await enqueue_order_event(db, order, "payment.succeeded")
        # Persist the local shipment task in the same transaction as payment success.
        # Carrier API calls run after the webhook response, so YooKassa is not held
        # open while Ozon/CDEK/5Post process the request. The DB task is durable;
        # the scheduled worker recovers it after an application restart.
        await enqueue_paid_order_dispatch(db, order)
    await db.commit()
    if provider_status == "succeeded" and order.payment_status == PaymentStatus.SUCCEEDED:
        background_tasks.add_task(_dispatch_paid_order_background, str(order.id))
        dispatch_result = {"status": "queued"}
    return {"status": "accepted", "duplicate": False, "carrier_dispatch": dispatch_result}

@router.get("/return-status/{order_id}")
async def get_payment_return_status(
    order_id: str,
    request: Request,
    background_tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Public, minimal payment-status endpoint used by the YooKassa return page."""
    try:
        parsed_order_id = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")

    # IP throttling applies before order lookup when the deployment's proxy CIDRs
    # are configured. Resource throttling below only creates buckets for real orders.
    await enforce_rate_limit(
        db, request, action="payment_return_ip",
        ip_limit=120, ip_period=timedelta(minutes=1),
    )

    # Read identifiers without holding row locks while waiting on YooKassa.
    order = await db.scalar(select(Order).where(Order.id == parsed_order_id))
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    payment = await db.scalar(
        select(Payment).where(Payment.order_id == order.id)
        .order_by(Payment.created_at.desc()).limit(1)
    )
    if payment is None or not payment.provider_payment_id:
        return {
            "order_id": str(order.id), "order_status": order.status.value,
            "payment_status": order.payment_status.value, "provider_status": None,
            "paid": False, "confirmed": False,
        }

    await enforce_rate_limit(
        db, request, action="payment_return_order", resource=str(order.id),
        resource_limit=40, resource_period=timedelta(minutes=1),
    )

    # The return redirect can arrive before the webhook. Reuse a very recent
    # provider response, then reconcile using the same event key as the webhook.
    provider_payment_id = payment.provider_payment_id
    expected_amount = payment.amount
    expected_currency = payment.currency
    checked_at = payment.provider_checked_at
    if checked_at is not None and checked_at.tzinfo is None:
        checked_at = checked_at.replace(tzinfo=timezone.utc)
    cache_is_fresh = (
        checked_at is not None
        and datetime.now(timezone.utc) - checked_at < timedelta(seconds=10)
        and isinstance(payment.provider_status_cache, dict)
        and isinstance(payment.provider_status_cache.get("status"), str)
    )
    if cache_is_fresh:
        provider_payment = payment.provider_status_cache
    else:
        await db.rollback()  # release the read transaction and connection before provider I/O
        provider_payment = await YooKassaClient().get_payment(provider_payment_id)
    provider_status = provider_payment.get("status")
    amount = (provider_payment.get("amount") or {}).get("value")
    currency = (provider_payment.get("amount") or {}).get("currency")
    if amount is None or Decimal(str(amount)) != expected_amount or currency != expected_currency:
        raise HTTPException(status_code=409, detail="Сумма или валюта платежа не совпадает")

    # Serialize reconciliation only after the external call. The webhook locks in
    # payment-then-order order, so use the same order here to avoid lock inversion.
    payment = await db.scalar(
        select(Payment).where(Payment.provider_payment_id == provider_payment_id).with_for_update()
    )
    order = await db.scalar(select(Order).where(Order.id == parsed_order_id).with_for_update())
    if payment is None or order is None or payment.order_id != order.id:
        raise HTTPException(status_code=409, detail="Платёж изменился. Повторите проверку")
    latest_payment_id = await db.scalar(
        select(Payment.id).where(Payment.order_id == order.id)
        .order_by(Payment.created_at.desc()).limit(1)
    )
    if latest_payment_id != payment.id or payment.amount != expected_amount or payment.currency != expected_currency:
        raise HTTPException(status_code=409, detail="Платёж изменился. Повторите проверку")

    payment.provider_checked_at = datetime.now(timezone.utc)
    payment.provider_status_cache = {
        "status": provider_status,
        "amount": provider_payment.get("amount"),
    }

    if provider_status == "succeeded":
        event_name = "payment.succeeded"
        event_key = f"{payment.provider_payment_id}:{event_name}"
        duplicate = await db.scalar(select(PaymentEvent.id).where(PaymentEvent.provider_event_id == event_key))
        if not duplicate:
            payment.status = PaymentStatus.SUCCEEDED
            payment.raw_response = provider_payment
            order.payment_status = PaymentStatus.SUCCEEDED
            old_status = order.status.value
            now = datetime.now(timezone.utc)
            reservations = (await db.execute(
                select(StockReservation).where(
                    StockReservation.order_id == order.id,
                    StockReservation.status.in_(["active", "expired"]),
                ).with_for_update()
            )).scalars().all()

            # On-time payment: keep the reserved quantity and confirm reservations.
            # If stock was already released or the order was cancelled, flag it
            # for manual stock review instead of silently reviving it.
            order_items = (await db.execute(
                select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.id)
            )).scalars().all()
            latest_history = None
            if order.status == OrderStatus.CANCELLED:
                latest_history = await db.scalar(
                    select(OrderStatusHistory)
                    .where(OrderStatusHistory.order_id == order.id)
                    .order_by(OrderStatusHistory.created_at.desc())
                    .limit(1)
                )
            manually_cancelled = is_manually_cancelled(
                order.status, latest_history.comment if latest_history else None
            )
            reservations_by_product = {r.product_id: r for r in reservations}
            can_mark_paid = (
                order.status == OrderStatus.AWAITING_PAYMENT
                and bool(order_items)
                and len(reservations_by_product) == len(order_items)
                and all(
                    (reservation := reservations_by_product.get(item.product_id)) is not None
                    and reservation.quantity == item.quantity
                    and reservation.status == "active"
                    and reservation.released_at is None
                    for item in order_items
                )
            )
            if can_mark_paid:
                for reservation in reservations:
                    reservation.status = "confirmed"
                order.status = OrderStatus.PAID
                comment = "Оплата подтверждена ЮKassa после возврата клиента"
            elif order.status == OrderStatus.PAID:
                comment = "Повторная проверка успешной оплаты ЮKassa"
            elif manually_cancelled:
                # Preserve the cancellation and release any reservation left active
                # by a concurrent cancellation/payment callback.
                for reservation in reservations:
                    if reservation.released_at is None:
                        balance = await db.scalar(select(StockBalance).where(
                            StockBalance.warehouse_id == reservation.warehouse_id,
                            StockBalance.product_id == reservation.product_id,
                        ).with_for_update())
                        if balance is not None:
                            balance.reserved_quantity = max(0, balance.reserved_quantity - reservation.quantity)
                        reservation.released_at = now
                    reservation.status = "expired"
                order.status = OrderStatus.CANCELLED
                comment = "Успешная оплата после ручной отмены; заказ оставлен отменённым, требуется возврат"
            else:
                for reservation in reservations:
                    if reservation.released_at is None:
                        balance = await db.scalar(select(StockBalance).where(
                            StockBalance.warehouse_id == reservation.warehouse_id,
                            StockBalance.product_id == reservation.product_id,
                        ).with_for_update())
                        if balance is not None:
                            balance.reserved_quantity = max(0, balance.reserved_quantity - reservation.quantity)
                        reservation.released_at = now
                    reservation.status = "expired"
                order.status = OrderStatus.WAITING_RESTOCK
                comment = "Оплата подтверждена ЮKassa, но резерв товара истёк или заказ требует проверки наличия"

            if old_status != order.status.value:
                db.add(OrderStatusHistory(
                    order_id=order.id, old_status=old_status,
                    new_status=order.status.value, comment=comment,
                ))
            receipt_status = provider_payment.get("receipt_registration")
            if receipt_status:
                receipt = await db.scalar(select(FiscalReceipt).where(
                    FiscalReceipt.payment_id == payment.id,
                    FiscalReceipt.receipt_type == "income",
                ).with_for_update())
                if receipt is None:
                    db.add(FiscalReceipt(
                        payment_id=payment.id, provider="yookassa", receipt_type="income",
                        status=receipt_status, payload={"payment_response": provider_payment},
                    ))
                else:
                    receipt.status = receipt_status
                    receipt.payload = {**(receipt.payload or {}), "payment_response": provider_payment}
            db.add(AuditLog(
                actor_user_id=None, action="payment.succeeded.return_check",
                entity_type="payment", entity_id=payment.id,
                details={"order_id": str(order.id), "order_number": order.order_number,
                        "amount": str(payment.amount), "currency": payment.currency, "provider": payment.provider},
            ))
            db.add(PaymentEvent(
                payment_id=payment.id, provider_event_id=event_key,
                event_type=event_name, payload={"source": "return_status", "object": provider_payment},
                processed_at=now,
            ))
            await enqueue_order_event(db, order, "payment.succeeded")
            await db.commit()
        else:
            # Already processed by webhook; keep the current database state.
            await db.commit()
    elif provider_status == "canceled":
        if payment.status != PaymentStatus.SUCCEEDED:
            payment.status = PaymentStatus.CANCELED
            payment.raw_response = provider_payment
            if order.payment_status != PaymentStatus.SUCCEEDED:
                order.payment_status = PaymentStatus.CANCELED
                await enqueue_order_event(db, order, "payment.canceled")
            await db.commit()
        else:
            await db.commit()
    else:
        # Persist the short provider-response cache for pending payments too.
        await db.commit()

    if provider_status == "succeeded" and order.status == OrderStatus.CANCELLED:
        await auto_refund_cancelled_order_payment(
            db, order, payment,
            reason=f"Автоматический возврат: заказ {order.order_number} отменён до подтверждения оплаты",
        )

    if (provider_status == "succeeded" and order.payment_status == PaymentStatus.SUCCEEDED
            and order.status not in (OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK, OrderStatus.COMPLETED)):
        await enqueue_paid_order_dispatch(db, order)
        await db.commit()
        background_tasks.add_task(_dispatch_paid_order_background, str(order.id))

    return {
        "order_id": str(order.id),
        "order_status": order.status.value,
        "payment_status": order.payment_status.value,
        "provider_status": provider_status,
        "paid": provider_status == "succeeded",
        "confirmed": order.status in (OrderStatus.PAID, OrderStatus.PROCESSING,
                                     OrderStatus.PACKED, OrderStatus.IN_TRANSIT,
                                     OrderStatus.READY_FOR_PICKUP, OrderStatus.READY_TO_SHIP,
                                     OrderStatus.SHIPPED, OrderStatus.COMPLETED),
    }


@router.get("/orders/{order_id}")
async def get_order_payments(
    order_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        parsed_id = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == parsed_id, Order.user_id == user.id))
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    payments = (await db.execute(
        select(Payment).where(Payment.order_id == order.id).order_by(Payment.created_at.desc())
    )).scalars().all()
    return [{
        "payment_id": p.provider_payment_id,
        "status": p.status.value,
        "amount": str(p.amount),
        "currency": p.currency,
        "confirmation_url": p.confirmation_url,
        "created_at": p.created_at.isoformat(),
    } for p in payments]

@router.post("/admin/{payment_id}/refunds", dependencies=[Depends(require_permission("refunds.create"))])
async def create_payment_refund(
    payment_id: str,
    body: dict,
    db: AsyncSession = Depends(get_db),
    actor: User = Depends(get_current_user),
):
    """Create a full or partial refund. Access is restricted by refunds.create."""
    from app.models.entities import Refund
    from sqlalchemy import func

    try:
        parsed_id = uuid.UUID(payment_id)
        amount = Decimal(str(body.get("amount")))
    except (ValueError, TypeError, ArithmeticError):
        raise HTTPException(status_code=422, detail="Некорректный ID платежа или сумма возврата")
    if not amount.is_finite() or amount <= 0 or amount.quantize(Decimal("0.01")) != amount:
        raise HTTPException(status_code=422, detail="Сумма возврата должна быть положительной и иметь не более двух знаков после запятой")

    payment = await db.scalar(select(Payment).where(Payment.id == parsed_id).with_for_update())
    if payment is None:
        raise HTTPException(status_code=404, detail="Платёж не найден")
    if payment.provider != "yookassa" or not payment.provider_payment_id:
        raise HTTPException(status_code=409, detail="Для платежа не настроен возврат через ЮKassa")
    if payment.status not in (PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED):
        raise HTTPException(status_code=409, detail="Возврат возможен только по успешно оплаченному платежу")

    reserved = await db.scalar(select(func.coalesce(func.sum(Refund.amount), 0)).where(
        Refund.payment_id == payment.id,
        Refund.status.in_(["pending", "processing", "succeeded"]),
    ))
    remaining = payment.amount - Decimal(str(reserved or 0))
    if amount > remaining:
        raise HTTPException(status_code=409, detail=f"Сумма превышает доступный остаток для возврата: {remaining:.2f} {payment.currency}")

    order = await db.scalar(select(Order).where(Order.id == payment.order_id))
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ платежа не найден")

    refund_receipt = None
    refund_request_payload = None
    if amount != payment.amount:
        # A partial refund must identify the exact returned goods and quantities.
        selected = body.get("items")
        if not isinstance(selected, list) or not selected:
            raise HTTPException(status_code=422, detail="Для частичного возврата передайте items: order_item_id и quantity")
        if not order.customer_email_snapshot:
            raise HTTPException(status_code=422, detail="В заказе отсутствует email для отправки чека возврата")
        order_items = (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id).with_for_update())).scalars().all()
        by_id = {str(row.id): row for row in order_items}
        requested = {}
        receipt_rows = []
        computed = Decimal("0.00")
        for entry in selected:
            try:
                item_id = str(uuid.UUID(str(entry.get("order_item_id"))))
                qty = int(entry.get("quantity"))
            except (ValueError, TypeError, AttributeError):
                raise HTTPException(status_code=422, detail="Некорректная позиция частичного возврата")
            if qty <= 0 or item_id not in by_id:
                raise HTTPException(status_code=422, detail="Позиция заказа не найдена или количество некорректно")
            if item_id in requested:
                raise HTTPException(status_code=422, detail="Нельзя дублировать одну позицию в items")
            row = by_id[item_id]
            already_returned = 0
            prior_refunds = (await db.execute(select(Refund).where(
                Refund.payment_id == payment.id,
                Refund.status.in_(["pending", "processing", "succeeded"]),
            ))).scalars().all()
            for prior in prior_refunds:
                for saved in (prior.request_payload or {}).get("items", []):
                    if saved.get("order_item_id") == item_id:
                        already_returned += int(saved.get("quantity", 0))
            if qty + already_returned > row.quantity:
                raise HTTPException(status_code=409, detail=f"Количество возврата превышает купленное для «{row.product_name_snapshot}»")
            requested[item_id] = qty
            computed += (Decimal(row.unit_price) * qty).quantize(Decimal("0.01"))
            receipt_rows.append({
                "description": row.product_name_snapshot,
                "quantity": qty,
                "unit_price": str(row.unit_price),
                "order_item_id": item_id,
            })
        if computed != amount:
            raise HTTPException(status_code=409, detail=f"Сумма выбранных товаров ({computed:.2f}) не совпадает с суммой возврата ({amount:.2f})")
        refund_receipt = build_partial_refund_receipt(
            email=order.customer_email_snapshot, currency=payment.currency, selected_items=receipt_rows
        )
        refund_request_payload = {"items": receipt_rows, "receipt": refund_receipt}
    else:
        # Full original-payment refund: YooKassa uses the receipt data from payment creation.
        refund_request_payload = {"items": "all"}

    idem = str(uuid.uuid4())
    refund = Refund(
        payment_id=payment.id,
        amount=amount,
        status="processing",
        reason=(body.get("reason") or "Возврат заказа")[:1000],
        idempotency_key=idem,
        request_payload=refund_request_payload,
    )
    db.add(refund)
    await db.flush()
    db.add(AuditLog(actor_user_id=actor.id, action="refund.created", entity_type="refund", entity_id=refund.id, details={"payment_id": str(payment.id), "order_id": str(order.id), "amount": str(amount), "currency": payment.currency, "reason": refund.reason}))
    await db.commit()
    await db.refresh(refund)

    # Persist the attempt before the network call. If the request times out, keep
    # status=processing and reconcile by idempotency key/provider dashboard; do not retry blindly.
    provider_refund = await YooKassaClient().create_refund(
        payment_id=payment.provider_payment_id,
        amount=amount,
        currency=payment.currency,
        idempotence_key=idem,
        description=f"Возврат заказа, платёж {payment.provider_payment_id}",
        receipt=refund_receipt,
    )
    refund.provider_refund_id = provider_refund.get("id")
    refund.status = provider_refund.get("status", "pending")
    refund.raw_response = provider_refund
    if provider_refund.get("receipt_registration"):
        db.add(FiscalReceipt(
            payment_id=payment.id,
            provider="yookassa",
            receipt_type="income_return",
            status=provider_refund.get("receipt_registration", "pending"),
            payload={"refund_id": provider_refund.get("id"), "refund_response": provider_refund},
        ))
    if refund.status == "succeeded":
        totals = await db.scalar(select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.payment_id == payment.id, Refund.status == "succeeded"
        ))
        # Include this refund if the provider's response was succeeded.
        payment.status = PaymentStatus.REFUNDED if Decimal(str(totals or 0)) >= payment.amount else PaymentStatus.PARTIALLY_REFUNDED
        refund_order = await db.scalar(select(Order).where(Order.id == payment.order_id).with_for_update())
        if refund_order is not None:
            refund_order.payment_status = payment.status
        await reverse_order_cashback(db, payment, refund)
    await db.commit()
    return {
        "refund_id": refund.provider_refund_id,
        "local_refund_id": str(refund.id),
        "status": refund.status,
        "amount": str(refund.amount),
        "currency": payment.currency,
    }


@router.get("/admin/{payment_id}/receipts", dependencies=[Depends(require_permission("fiscal.read"))])
async def get_payment_receipts(payment_id: str, db: AsyncSession = Depends(get_db)):
    try:
        parsed_id = uuid.UUID(payment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор платежа")
    payment = await db.scalar(select(Payment).where(Payment.id == parsed_id))
    if payment is None:
        raise HTTPException(status_code=404, detail="Платёж не найден")
    receipts = (await db.execute(
        select(FiscalReceipt).where(FiscalReceipt.payment_id == payment.id)
        .order_by(FiscalReceipt.created_at.asc())
    )).scalars().all()
    # Refresh registration statuses from YooKassa; the fiscal receipt may finish
    # registering after the initial payment/refund webhook has been processed.
    if payment.provider == "yookassa" and payment.provider_payment_id:
        client = YooKassaClient()
        provider_payment = await client.get_payment(payment.provider_payment_id)
        income_status = provider_payment.get("receipt_registration")
        for row in receipts:
            if row.receipt_type == "income" and income_status:
                row.status = income_status
                row.payload = {**(row.payload or {}), "payment_response": provider_payment}
            elif row.receipt_type == "income_return":
                refund_id = (row.payload or {}).get("refund_id")
                if refund_id:
                    provider_refund = await client.get_refund(refund_id)
                    if provider_refund.get("receipt_registration"):
                        row.status = provider_refund["receipt_registration"]
                    row.payload = {**(row.payload or {}), "refund_response": provider_refund}
        await db.commit()
    return [{
        "id": str(row.id),
        "provider": row.provider,
        "type": row.receipt_type,
        "status": row.status,
        "receipt_url": row.receipt_url,
        "fiscal_document_number": row.fiscal_document_number,
        "created_at": row.created_at.isoformat(),
    } for row in receipts]
