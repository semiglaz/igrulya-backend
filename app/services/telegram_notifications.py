from __future__ import annotations

from html import escape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.config import settings
from app.models.entities import NotificationEvent, Order, OrderItem


def configured_chat_ids() -> list[str]:
    return list(dict.fromkeys(x.strip() for x in settings.telegram_admin_chat_ids.split(",") if x.strip()))


async def enqueue_order_event(db: AsyncSession, order: Order, event_type: str, *, dedupe_suffix: str | None = None) -> None:
    if not settings.telegram_notifications_enabled:
        return
    suffix = dedupe_suffix or event_type
    dedupe_key = f"{order.id}:{suffix}"
    exists = await db.scalar(select(NotificationEvent.id).where(NotificationEvent.dedupe_key == dedupe_key))
    if exists:
        return
    items = (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.created_at))).scalars().all()
    payload = {
        "order_id": str(order.id), "order_number": order.order_number,
        "status": order.status.value if hasattr(order.status, "value") else str(order.status),
        "payment_status": order.payment_status.value if hasattr(order.payment_status, "value") else str(order.payment_status),
        "grand_total": str(order.grand_total), "currency": order.currency,
        "customer_name": order.customer_name_snapshot,
        "delivery_provider": order.delivery_provider,
        "delivery_point_code": order.delivery_point_code_snapshot,
        "items": [{"name": i.product_name_snapshot, "quantity": i.quantity, "unit_price": str(i.unit_price), "line_total": str(i.line_total)} for i in items],
        "crm_url": "https://admin.igrulyashop.ru",
    }
    db.add(NotificationEvent(
        event_type=event_type, dedupe_key=dedupe_key, payload=payload,
        recipient_chat_ids=configured_chat_ids(),
    ))
