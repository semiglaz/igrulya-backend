from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from html import escape
import httpx
from sqlalchemy import select
from zoneinfo import ZoneInfo
from app.core.config import settings
from app.db import SessionLocal
from app.models.entities import NotificationEvent, NotificationDelivery

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("igrulya.telegram_worker")
POLL_SECONDS = 3
MAX_ATTEMPTS = 12

_TELEGRAM_BOT_URL = re.compile(
    r"(https?://api\.telegram\.org/bot)[^/\s'\"<>]+",
    re.IGNORECASE,
)


def redact_telegram_bot_url(value: str) -> str:
    """Hide Telegram's path-based bot credential before it reaches logs."""
    return _TELEGRAM_BOT_URL.sub(lambda match: f"{match.group(1)}[REDACTED]", value)


class TelegramBotTokenLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        original = record.getMessage()
        message = redact_telegram_bot_url(original)
        if message != original:
            record.msg = message
            record.args = ()
        return True


_httpx_logger = logging.getLogger("httpx")
if not any(isinstance(item, TelegramBotTokenLogFilter) for item in _httpx_logger.filters):
    _httpx_logger.addFilter(TelegramBotTokenLogFilter())


def telegram_error_category(status_code: int, description: object = "") -> str:
    """Return a bounded diagnostic code without persisting Telegram response text."""
    normalized = str(description or "").casefold()
    if "chat not found" in normalized:
        return "chat_not_found"
    if "can't parse entities" in normalized or "cannot parse entities" in normalized:
        return "invalid_message_format"
    if "message is too long" in normalized:
        return "message_too_long"
    if "bot was blocked" in normalized:
        return "bot_blocked"
    if status_code == 401:
        return "invalid_bot_token"
    if status_code == 403:
        return "forbidden"
    if status_code == 429:
        return "rate_limited"
    if status_code == 400:
        return "bad_request"
    if status_code >= 500:
        return "telegram_service_error"
    return "telegram_rejected"


def telegram_error_retryable(status_code: int) -> bool:
    return status_code == 429 or status_code >= 500


class TelegramAPIError(RuntimeError):
    def __init__(self, status_code: int, category: str):
        self.status_code = status_code
        self.category = category
        super().__init__(f"Telegram API HTTP {status_code} ({category})")

# Human-readable labels for internal enum values stored in the database.
ORDER_STATUS_RU = {
    "new": "Новый",
    "awaiting_payment": "Ожидает оплаты",
    "paid": "Оплачен",
    "processing": "В обработке",
    "ready_to_ship": "Готов к отправке",
    "shipped": "Передан в доставку",
    "completed": "Завершён",
    "cancelled": "Отменён",
    "waiting_restock": "Ожидает поступления товара",
    "packed": "Упакован",
    "in_transit": "В пути",
    "ready_for_pickup": "Готов к выдаче",
}

PAYMENT_STATUS_RU = {
    "pending": "Ожидает оплаты",
    "succeeded": "Успешно оплачена",
    "canceled": "Отменена",
    "cancelled": "Отменена",
    "failed": "Не прошла",
    "partially_refunded": "Частично возвращена",
    "refunded": "Возвращена",
}

SHIPMENT_STATUS_RU = {
    "created": "Создано",
    "label_created": "Этикетка создана",
    "handed_over": "Передано перевозчику",
    "in_transit": "В пути",
    "ready_for_pickup": "Готово к выдаче",
    "delivered": "Доставлено",
    "cancelled": "Отменено",
}

def translate_status(value: object, labels: dict[str, str]) -> str:
    raw = value.value if hasattr(value, "value") else str(value or "")
    return labels.get(raw.lower(), raw or "—")

def render_message(event: NotificationEvent) -> str:
    p = event.payload or {}
    labels = {
        "order.created": "НОВЫЙ ЗАКАЗ",
        "payment.succeeded": "ЗАКАЗ ОПЛАЧЕН",
        "payment.canceled": "ОПЛАТА ОТМЕНЕНА",
        "order.cancelled": "ЗАКАЗ ОТМЕНЁН",
        "shipment.failed": "ОШИБКА СОЗДАНИЯ ОТПРАВЛЕНИЯ",
    }
    title = labels.get(event.event_type, event.event_type.upper())
    created_at = event.created_at
    if created_at is not None:
        local_time = created_at.astimezone(ZoneInfo("Asia/Yekaterinburg")).strftime("%d.%m.%Y %H:%M")
        time_line = f"\n<code>{local_time} · Екатеринбург</code>"
    else:
        time_line = ""
    lines = [f"<b>ИГРУЛЯ · {title}</b>{time_line}", f"<b>Заказ:</b> {escape(str(p.get('order_number', '—')))}"]
    if event.event_type == "order.created":
        lines.append("<b>Товары:</b>")
        for item in p.get("items", []):
            lines.append(f"• {escape(str(item.get('name', 'Товар')))} — {int(item.get('quantity', 0))} × {escape(str(item.get('unit_price', '0')))} ₽ = {escape(str(item.get('line_total', '0')))} ₽")
    lines += [
        f"<b>Покупатель:</b> {escape(str(p.get('customer_name') or '—'))}",
        f"<b>Статус заказа:</b> {escape(translate_status(p.get('status'), ORDER_STATUS_RU))}",
        f"<b>Оплата:</b> {escape(translate_status(p.get('payment_status'), PAYMENT_STATUS_RU))}",
    ]
    if p.get("delivery_provider"):
        lines.append(f"<b>Доставка:</b> {escape(str(p['delivery_provider']))}")
    if p.get("delivery_point_code"):
        lines.append(f"<b>Код ПВЗ:</b> {escape(str(p['delivery_point_code']))}")
    lines += [f"<b>Итого:</b> {escape(str(p.get('grand_total', '0')))} {escape(str(p.get('currency', 'RUB')))}",
              f"<a href=\"https://admin.igrulyashop.ru\">Открыть CRM</a>"]
    return "\n".join(lines)

async def fanout_events() -> None:
    async with SessionLocal() as db:
        events = (await db.execute(select(NotificationEvent).where(
            NotificationEvent.fanout_created_at.is_(None)
        ).order_by(NotificationEvent.created_at).limit(30).with_for_update(skip_locked=True))).scalars().all()
        for event in events:
            recipients = event.recipient_chat_ids or [
                x.strip() for x in settings.telegram_admin_chat_ids.split(",") if x.strip()
            ]
            if not recipients:
                # Keep the outbox event pending until administrator chat IDs are configured.
                continue
            for chat_id in recipients:
                exists = await db.scalar(select(NotificationDelivery.id).where(
                    NotificationDelivery.event_id == event.id, NotificationDelivery.chat_id == str(chat_id)
                ))
                if not exists:
                    db.add(NotificationDelivery(event_id=event.id, chat_id=str(chat_id), status="pending"))
            event.fanout_created_at = datetime.now(timezone.utc)
        await db.commit()

async def deliver_one(client: httpx.AsyncClient, token: str) -> bool:
    async with SessionLocal() as db:
        now = datetime.now(timezone.utc)
        # Recover jobs left in sending state after a worker crash.
        stale = (await db.execute(select(NotificationDelivery).where(
            NotificationDelivery.status == "sending",
            NotificationDelivery.locked_at <= now - timedelta(minutes=5),
        ).with_for_update(skip_locked=True).limit(50))).scalars().all()
        for item in stale:
            item.status = "retry"
            item.next_attempt_at = now
            item.locked_at = None
        delivery = await db.scalar(select(NotificationDelivery).where(
            NotificationDelivery.status.in_(["pending", "retry"]),
            NotificationDelivery.next_attempt_at <= now,
            NotificationDelivery.attempts < MAX_ATTEMPTS,
        ).order_by(NotificationDelivery.next_attempt_at, NotificationDelivery.created_at)
         .with_for_update(skip_locked=True))
        if delivery is None:
            return False
        delivery.status = "sending"
        delivery.locked_at = now
        delivery.attempts += 1
        await db.commit()
        delivery_id = delivery.id
        event = await db.get(NotificationEvent, delivery.event_id)
        chat_id = delivery.chat_id
        text = render_message(event) if event else "ИГРУЛЯ: событие уведомления недоступно"
    try:
        response = await client.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": text, "parse_mode": "HTML", "disable_web_page_preview": True},
        )
        data = response.json()
        if response.is_error or data.get("ok") is not True:
            raise TelegramAPIError(
                response.status_code,
                telegram_error_category(response.status_code, data.get("description")),
            )
        message_id = (data.get("result") or {}).get("message_id")
        async with SessionLocal() as db:
            row = await db.get(NotificationDelivery, delivery_id)
            if row:
                row.status = "sent"
                row.sent_at = datetime.now(timezone.utc)
                row.locked_at = None
                row.telegram_message_id = message_id
                row.last_error = None
                await db.commit()
    except Exception as exc:
        if isinstance(exc, TelegramAPIError):
            safe_error = str(exc)
        elif isinstance(exc, httpx.RequestError):
            safe_error = f"Telegram transport error ({type(exc).__name__})"
        else:
            safe_error = f"Telegram delivery error ({type(exc).__name__})"
        async with SessionLocal() as db:
            row = await db.get(NotificationDelivery, delivery_id)
            if row:
                row.last_error = safe_error[:256]
                row.locked_at = None
                permanent_api_rejection = (
                    isinstance(exc, TelegramAPIError)
                    and not telegram_error_retryable(exc.status_code)
                )
                if permanent_api_rejection or row.attempts >= MAX_ATTEMPTS:
                    row.status = "failed"
                else:
                    row.status = "retry"
                    row.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=min(3600, 15 * (2 ** (row.attempts - 1))))
                await db.commit()
        log.error("Telegram delivery failed; delivery_id=%s; %s", delivery_id, safe_error)
    return True

async def run_forever() -> None:
    """Run the Telegram outbox poller inside the Backend process."""
    token = settings.telegram_bot_token
    if not settings.telegram_notifications_enabled:
        log.info("Telegram notifications are disabled; poller will not start")
        return
    if not token:
        log.warning("TELEGRAM_BOT_TOKEN is empty; Telegram poller will not start")
        return
    log.info("Telegram notification poller started inside Backend")
    timeout = httpx.Timeout(15.0, connect=5.0)
    async with httpx.AsyncClient(timeout=timeout) as client:
        while True:
            try:
                await fanout_events()
                did_work = await deliver_one(client, token)
                if not did_work:
                    await asyncio.sleep(POLL_SECONDS)
            except asyncio.CancelledError:
                log.info("Telegram notification poller is stopping")
                raise
            except Exception:
                log.exception("Telegram poller iteration failed; will retry")
                await asyncio.sleep(POLL_SECONDS)
