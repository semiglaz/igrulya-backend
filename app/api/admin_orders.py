from datetime import datetime, timezone
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_deps import require_permission, get_current_staff, staff_has_permission
from app.api.deps import get_current_user
from app.db import get_db
from app.services.telegram_notifications import enqueue_order_event
from app.models.entities import (
    AuditLog, Order, OrderItem, OrderStatus, OrderStatusHistory,
    PaymentStatus, Payment, Refund, StockBalance, StockReservation, Shipment, ShipmentEvent, ShipmentStatus, User, StaffAccount,
)

router = APIRouter(prefix="/admin/orders", tags=["admin-orders"])

from app.services.order_status_policy import ALLOWED_ADMIN_TRANSITIONS
from app.services.loyalty import award_order_cashback
from app.services.referrals import reward_referral_after_completed_order
from app.services.automatic_refunds import auto_refund_cancelled_order_payment

class OrderStatusChange(BaseModel):
    status: OrderStatus
    comment: str | None = Field(default=None, max_length=1000)


def _uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")


async def _order_payload(db: AsyncSession, order: Order) -> dict:
    items = (await db.execute(
        select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.created_at)
    )).scalars().all()
    history = (await db.execute(
        select(OrderStatusHistory).where(OrderStatusHistory.order_id == order.id)
        .order_by(OrderStatusHistory.created_at)
    )).scalars().all()
    shipments = (await db.execute(
        select(Shipment).where(Shipment.order_id == order.id).order_by(Shipment.created_at.desc())
    )).scalars().all()
    shipment_payload = []
    for shipment in shipments:
        events = (await db.execute(
            select(ShipmentEvent).where(ShipmentEvent.shipment_id == shipment.id)
            .order_by(ShipmentEvent.event_time, ShipmentEvent.created_at)
        )).scalars().all()
        shipment_payload.append({
            "id": str(shipment.id), "provider": shipment.provider,
            "provider_shipment_id": shipment.provider_shipment_id,
            "tracking_number": shipment.tracking_number,
            "sender_pickup_point_snapshot": shipment.sender_pickup_point_snapshot,
            "status": shipment.status.value, "cost": str(shipment.cost) if shipment.cost is not None else None,
            "auto_dispatch_status": shipment.auto_dispatch_status,
            "auto_dispatch_attempts": shipment.auto_dispatch_attempts,
            "auto_dispatch_error": shipment.auto_dispatch_error,
            "auto_dispatch_updated_at": shipment.auto_dispatch_updated_at.isoformat() if shipment.auto_dispatch_updated_at else None,
            "fivepost_supply_id": (shipment.recipient_snapshot or {}).get("fivepost_supply_id"),
            "fivepost_supply_number": (shipment.recipient_snapshot or {}).get("fivepost_supply_number"),
            "fivepost_supply_status": (shipment.recipient_snapshot or {}).get("fivepost_supply_status"),
            "fivepost_supply_submission_status": (shipment.recipient_snapshot or {}).get("fivepost_supply_submission_status"),
            "events": [{
                "status": event.normalized_status, "description": event.description,
                "location": event.location,
                "event_time": event.event_time.isoformat() if event.event_time else None,
            } for event in events],
        })
    return {
        "id": str(order.id), "order_number": order.order_number,
        "user_id": str(order.user_id), "status": order.status.value,
        "payment_status": order.payment_status.value,
        "subtotal": str(order.subtotal), "discount_total": str(order.discount_total),
        "cashback_rate_snapshot": str(order.cashback_rate_snapshot) if order.cashback_rate_snapshot is not None else None,
        "delivery_total": str(order.delivery_total), "grand_total": str(order.grand_total),
        "currency": order.currency,
        "customer": {
            "name": order.customer_name_snapshot, "phone": order.customer_phone_snapshot,
            "email": order.customer_email_snapshot,
        },
        "delivery": {
            "provider": order.delivery_provider,
            "point_code": order.delivery_point_code_snapshot,
            "address": order.delivery_address_snapshot,
        },
        "promo_code": order.promo_code_snapshot,
        "shipments": shipment_payload,
        "reservation_expires_at": order.reserve_expires_at.isoformat() if order.reserve_expires_at else None,
        "created_at": order.created_at.isoformat(),
        "items": [{
            "product_id": str(x.product_id) if x.product_id else None,
            "name": x.product_name_snapshot, "article": x.article_snapshot,
            "unit_price": str(x.unit_price), "quantity": x.quantity,
            "line_total": str(x.line_total),
        } for x in items],
        "status_history": [{
            "old_status": x.old_status, "new_status": x.new_status,
            "comment": x.comment, "created_at": x.created_at.isoformat(),
        } for x in history],
    }


@router.get("", dependencies=[Depends(require_permission("orders.read"))])
async def list_orders(
    q: str | None = Query(default=None, max_length=80),
    status: OrderStatus | None = None,
    payment_status: PaymentStatus | None = None,
    date_from: datetime | None = None,
    date_to: datetime | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    conditions = []
    if q:
        term = f"%{q.strip()}%"
        conditions.append(or_(Order.order_number.ilike(term), Order.customer_phone_snapshot.ilike(term)))
    if status is not None:
        conditions.append(Order.status == status)
    if payment_status is not None:
        conditions.append(Order.payment_status == payment_status)
    if date_from is not None:
        conditions.append(Order.created_at >= date_from)
    if date_to is not None:
        conditions.append(Order.created_at <= date_to)
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from не может быть позже date_to")

    total = await db.scalar(select(func.count(Order.id)).where(*conditions)) or 0
    rows = (await db.execute(
        select(Order).where(*conditions).order_by(Order.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    return {
        "items": [{
            "id": str(o.id), "order_number": o.order_number,
            "status": o.status.value, "payment_status": o.payment_status.value,
            "customer_name": o.customer_name_snapshot,
            "customer_phone": o.customer_phone_snapshot,
            "grand_total": str(o.grand_total), "currency": o.currency,
            "created_at": o.created_at.isoformat(),
        } for o in rows],
        "page": page, "page_size": page_size, "total": total,
    }


@router.get("/can-cancel", dependencies=[Depends(require_permission("orders.cancel_any"))])
async def can_cancel_orders():
    """CRM capability endpoint; only owner/administrator roles receive this permission."""
    return {"allowed": True}


@router.get("/{order_id}", dependencies=[Depends(require_permission("orders.read"))])
async def get_admin_order(order_id: str, db: AsyncSession = Depends(get_db)):
    order = await db.get(Order, _uuid(order_id))
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    return await _order_payload(db, order)


@router.get("/{order_id}/payments", dependencies=[Depends(require_permission("orders.read"))])
async def list_admin_order_payments(order_id: str, db: AsyncSession = Depends(get_db)):
    """Return payment attempts and refund states for the CRM order detail view."""
    order = await db.get(Order, _uuid(order_id))
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    payments = (await db.execute(
        select(Payment).where(Payment.order_id == order.id).order_by(Payment.created_at.desc())
    )).scalars().all()
    result = []
    for payment in payments:
        refunds = (await db.execute(
            select(Refund).where(Refund.payment_id == payment.id).order_by(Refund.created_at.desc())
        )).scalars().all()
        result.append({
            "id": str(payment.id),
            "provider": payment.provider,
            "provider_payment_id": payment.provider_payment_id,
            "status": payment.status.value,
            "amount": str(payment.amount),
            "currency": payment.currency,
            "created_at": payment.created_at.isoformat(),
            "refunds": [{
                "id": str(refund.id),
                "provider_refund_id": refund.provider_refund_id,
                "status": refund.status,
                "amount": str(refund.amount),
                "reason": refund.reason,
                "created_at": refund.created_at.isoformat(),
            } for refund in refunds],
        })
    return result


@router.patch("/{order_id}/status", dependencies=[Depends(require_permission("orders.write"))])
async def change_order_status(
    order_id: str,
    payload: OrderStatusChange,
    staff_user: User = Depends(get_current_user),
    staff_account: StaffAccount = Depends(get_current_staff),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(Order.id == _uuid(order_id)).with_for_update())
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if payload.status == order.status:
        return {"id": str(order.id), "status": order.status.value, "changed": False}
    if payload.status == OrderStatus.CANCELLED and not await staff_has_permission(
        db, staff_account.id, "orders.cancel_any"
    ):
        raise HTTPException(
            status_code=403,
            detail="Отменять заказы при любом статусе может только владелец или администратор",
        )
    # Owner/administrator may cancel from any current status; other staff cannot.
    if payload.status not in ALLOWED_ADMIN_TRANSITIONS.get(order.status, set()) and payload.status != OrderStatus.CANCELLED:
        raise HTTPException(status_code=409, detail=f"Недопустимый переход статуса: {order.status.value} -> {payload.status.value}")
    if payload.status == OrderStatus.COMPLETED and order.payment_status not in {PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED}:
        raise HTTPException(status_code=409, detail="Нельзя завершить неоплаченный заказ")
    if payload.status in {
        OrderStatus.PROCESSING, OrderStatus.PACKED, OrderStatus.IN_TRANSIT,
        OrderStatus.READY_FOR_PICKUP, OrderStatus.READY_TO_SHIP, OrderStatus.SHIPPED,
    } and order.payment_status != PaymentStatus.SUCCEEDED:
        raise HTTPException(status_code=409, detail="Нельзя передать неоплаченный заказ в обработку или подготовку к отправке")
    old_status = order.status.value
    if payload.status == OrderStatus.CANCELLED:
        # Release stock only before handover. Once in transit/ready/completed,
        # stock may already have left the warehouse and must be reconciled manually.
        stock_already_dispatched = order.status in {
            OrderStatus.IN_TRANSIT, OrderStatus.SHIPPED,
            OrderStatus.READY_FOR_PICKUP, OrderStatus.COMPLETED,
        } or bool(await db.scalar(select(Shipment.id).where(
            Shipment.order_id == order.id,
            Shipment.status.in_([
                ShipmentStatus.HANDED_OVER, ShipmentStatus.IN_TRANSIT,
                ShipmentStatus.READY_FOR_PICKUP, ShipmentStatus.DELIVERED,
            ]),
        ).limit(1)))
        if not stock_already_dispatched:
            reservations = (await db.execute(
                select(StockReservation).where(
                    StockReservation.order_id == order.id,
                    StockReservation.status.in_(["active", "confirmed"]),
                    StockReservation.released_at.is_(None),
                ).with_for_update()
            )).scalars().all()
            for reservation in reservations:
                balance = await db.scalar(select(StockBalance).where(
                    StockBalance.warehouse_id == reservation.warehouse_id,
                    StockBalance.product_id == reservation.product_id,
                ).with_for_update())
                if balance is None or balance.reserved_quantity < reservation.quantity:
                    raise HTTPException(status_code=409, detail="Невозможно отменить заказ: складской резерв не согласован с остатками")
                balance.reserved_quantity -= reservation.quantity
                reservation.status = "released"
                reservation.released_at = datetime.now(timezone.utc)
    order.status = payload.status
    db.add(OrderStatusHistory(
        order_id=order.id, old_status=old_status, new_status=payload.status.value,
        comment=payload.comment.strip() if payload.comment and payload.comment.strip() else None, changed_by=staff_user.id,
    ))
    if payload.status == OrderStatus.COMPLETED:
        await award_order_cashback(db, order)
        await reward_referral_after_completed_order(db, order)
    db.add(AuditLog(
        actor_user_id=staff_user.id, action="order.status_changed",
        entity_type="order", entity_id=order.id,
        details={"old_status": old_status, "new_status": payload.status.value, "comment": payload.comment.strip() if payload.comment and payload.comment.strip() else None},
    ))
    if payload.status == OrderStatus.CANCELLED:
        await enqueue_order_event(db, order, "order.cancelled", dedupe_suffix=f"order.cancelled.admin.{order.id}")
        # Trigger a refund for any captured payment. Pending payments are checked
        # against YooKassa and refunded later if a success arrives after cancellation.
        payments = (await db.execute(
            select(Payment).where(Payment.order_id == order.id).order_by(Payment.created_at.desc())
        )).scalars().all()
        for payment in payments:
            await auto_refund_cancelled_order_payment(
                db, order, payment,
                reason=f"Автоматический возврат: заказ {order.order_number} отменён администратором",
            )
    await db.commit()
    return {"id": str(order.id), "status": order.status.value, "changed": True}
