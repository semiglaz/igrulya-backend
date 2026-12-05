from __future__ import annotations

import json
import uuid
import logging
from datetime import datetime, timezone, timedelta
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.entities import (
    Order, OrderItem, OrderStatus, PaymentStatus, Product,
    Shipment, ShipmentStatus,
)
from app.services.cdek import CDEKClient, ensure_cdek_request_uuid
from app.services.fivepost import FivePostClient
from app.services.ozon_delivery import OzonDeliveryClient


class CarrierConfigurationError(Exception):
    """The order is paid, but carrier/account data required for dispatch is absent."""


class CarrierRequestError(Exception):
    """A carrier rejected a request or returned an incomplete response."""


logger = logging.getLogger(__name__)


def _ozon_method_diagnostic(value: Any, *, _key: str = "") -> Any:
    """Preserve nested Ozon response structure while redacting personal/secret fields."""
    key = _key.lower()
    if any(token in key for token in ("phone", "email", "token", "secret", "password", "authorization")):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {
            str(child_key): _ozon_method_diagnostic(child_value, _key=str(child_key))
            for child_key, child_value in value.items()
        }
    if isinstance(value, list):
        return [_ozon_method_diagnostic(item) for item in value[:100]]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _ozon_cutoff_diagnostic(value: Any) -> dict[str, Any]:
    """Return safe timestamp diagnostics without assuming a timezone for naive values."""
    now = datetime.now(timezone.utc)
    result: dict[str, Any] = {"cutoff_at": value, "now_utc": now.isoformat(), "timezone_aware": None, "delta_seconds": None}
    if not value:
        result["parse_status"] = "missing"
        return result
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        result["timezone_aware"] = parsed.tzinfo is not None and parsed.utcoffset() is not None
        result["parsed_iso"] = parsed.isoformat()
        if result["timezone_aware"]:
            result["delta_seconds"] = round((parsed.astimezone(timezone.utc) - now).total_seconds(), 3)
        result["parse_status"] = "ok"
    except (TypeError, ValueError):
        result["parse_status"] = "invalid"
    return result


TERMINAL_ORDER_STATUSES = {
    OrderStatus.CANCELLED,
    OrderStatus.WAITING_RESTOCK,
    OrderStatus.COMPLETED,
}
ACTIVE_DISPATCH_STATUSES = {"pending", "processing", "failed", "needs_configuration", "succeeded", "manual"}


def _decimal(value: Any) -> Decimal:
    try:
        return Decimal(str(value or 0))
    except Exception:
        return Decimal("0")


def _money(value: Any) -> str:
    return str(_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _point_snapshot(order: Order) -> dict[str, Any]:
    value: Any = order.delivery_address_snapshot or {}
    if isinstance(value, str):
        import json
        try:
            value = json.loads(value)
        except Exception:
            value = {}
    if not isinstance(value, dict):
        return {}
    point = value.get("pickup_point")
    if isinstance(point, dict):
        return point
    # Older checkout snapshots may store the pickup point as the root object.
    return value


def _phone(value: str | None, *, plus: bool = False) -> str:
    digits = "".join(ch for ch in str(value or "") if ch.isdigit())
    if not digits:
        return ""
    if digits.startswith("8") and len(digits) == 11:
        digits = "7" + digits[1:]
    if len(digits) == 10:
        digits = "7" + digits
    return f"+{digits}" if plus else digits


async def enqueue_paid_order_dispatch(db: AsyncSession, order: Order) -> Shipment | None:
    """Create a local carrier-dispatch task inside the successful-payment transaction."""
    if order.payment_status != PaymentStatus.SUCCEEDED or order.status in TERMINAL_ORDER_STATUSES:
        return None
    provider = str(order.delivery_provider or "").strip().lower()
    if provider not in {"ozon", "cdek", "fivepost", "5post"}:
        return None
    # Keep the canonical DB value aligned with the existing 5Post webhook,
    # refresh, label and cancellation endpoints.
    if provider == "fivepost":
        provider = "5post"
    provider_values = [provider, "fivepost"] if provider == "5post" else [provider]
    shipment = await db.scalar(
        select(Shipment).where(
            Shipment.order_id == order.id,
            Shipment.provider.in_(provider_values),
        ).with_for_update()
    )
    if shipment is None:
        shipment = Shipment(
            order_id=order.id,
            provider=provider,
            status=ShipmentStatus.CREATED,
            recipient_snapshot={"dispatch_source": "yookassa.payment_succeeded"},
            sender_pickup_point_snapshot=_sender_mode_snapshot(provider),
            auto_dispatch_status="pending",
            auto_dispatch_attempts=0,
            auto_dispatch_error=None,
            auto_dispatch_updated_at=datetime.now(timezone.utc),
        )
        db.add(shipment)
        await db.flush()
    elif not shipment.provider_shipment_id and shipment.auto_dispatch_status == "manual":
        shipment.auto_dispatch_status = "pending"
        shipment.auto_dispatch_error = None
        shipment.auto_dispatch_updated_at = datetime.now(timezone.utc)
        if shipment.sender_pickup_point_snapshot is None:
            shipment.sender_pickup_point_snapshot = _sender_mode_snapshot(provider)
    return shipment


def _sender_mode_snapshot(provider: str) -> dict[str, Any]:
    if provider == "ozon":
        return {
            "mode": "existing_ozon_dropoff_method",
            "description": "Самостоятельная сдача в уже настроенный пункт отгрузки Ozon",
        }
    if provider == "cdek":
        return {
            "mode": "self_dropoff",
            "code": settings.cdek_shipment_point,
            "description": "Самостоятельная сдача в пункт приёма СДЭК",
        }
    return {
        "mode": "self_dropoff_supply",
        "sender_location_code": settings.fivepost_sender_location,
        "warehouse_id": settings.fivepost_warehouse_id,
        "dropoff_point_id": settings.fivepost_dropoff_point_id,
        "description": "Самостоятельная сдача поставки в пункт приёма 5Post",
    }


async def _load_order_goods(db: AsyncSession, order: Order) -> tuple[list[dict[str, Any]], dict[str, int]]:
    items = (await db.execute(
        select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.created_at, OrderItem.id)
    )).scalars().all()
    if not items:
        raise CarrierConfigurationError("В заказе нет товарных позиций.")

    product_ids = [item.product_id for item in items if item.product_id]
    products = (await db.execute(select(Product).where(Product.id.in_(product_ids)))).scalars().all() if product_ids else []
    product_map = {product.id: product for product in products}
    packed_items: list[dict[str, Any]] = []
    total_weight_g = 0
    box_length_cm = Decimal("0")
    box_width_cm = Decimal("0")
    box_height_cm = Decimal("0")
    missing: list[str] = []

    for item in items:
        product = product_map.get(item.product_id) if item.product_id else None
        weight = product.weight_grams if product else None
        length = _decimal(product.length_cm) if product and product.length_cm is not None else Decimal("0")
        width = _decimal(product.width_cm) if product and product.width_cm is not None else Decimal("0")
        height = _decimal(product.height_cm) if product and product.height_cm is not None else Decimal("0")
        if not weight or min(length, width, height) <= 0:
            missing.append(item.product_name_snapshot)
        else:
            total_weight_g += int(weight) * int(item.quantity)
            box_length_cm = max(box_length_cm, length)
            box_width_cm = max(box_width_cm, width)
            # This is deliberately marked as an estimate; physical box dimensions
            # must be checked before the parcel is handed to the carrier.
            box_height_cm += height * int(item.quantity)
        packed_items.append({
            "order_item_id": str(item.id),
            "name": item.product_name_snapshot,
            "sku": item.article_snapshot or str(item.product_id or item.id),
            "quantity": int(item.quantity),
            "unit_price": _decimal(item.unit_price),
            "line_total": _decimal(item.line_total),
            "weight_grams": int(weight) if weight else None,
            "length_cm": length if length > 0 else None,
            "width_cm": width if width > 0 else None,
            "height_cm": height if height > 0 else None,
        })
    if missing:
        preview = ", ".join(dict.fromkeys(missing))
        raise CarrierConfigurationError(
            "Не заполнены вес и/или габариты товаров в каталоге: " + preview + ". Заполните карточки товаров и повторите отправку."
        )
    if total_weight_g <= 0 or min(box_length_cm, box_width_cm, box_height_cm) <= 0:
        raise CarrierConfigurationError("Не удалось рассчитать положительные вес и габариты посылки.")
    return packed_items, {
        "weight_grams": total_weight_g,
        "length_mm": max(1, int((box_length_cm * 10).to_integral_value(rounding=ROUND_CEILING))),
        "width_mm": max(1, int((box_width_cm * 10).to_integral_value(rounding=ROUND_CEILING))),
        "height_mm": max(1, int((box_height_cm * 10).to_integral_value(rounding=ROUND_CEILING))),
        "length_cm": max(1, int(box_length_cm.to_integral_value(rounding=ROUND_CEILING))),
        "width_cm": max(1, int(box_width_cm.to_integral_value(rounding=ROUND_CEILING))),
        "height_cm": max(1, int(box_height_cm.to_integral_value(rounding=ROUND_CEILING))),
        "weight_mg": total_weight_g * 1000,
    }


async def _resolve_ozon_method(client: OzonDeliveryClient) -> tuple[int, dict[str, Any]]:
    configured_id = settings.ozon_shipment_method_id
    if configured_id:
        # Ozon Delivery API expects an array of IDs and returns shipment_methods[].
        result = await client.shipment_method_info({"shipment_method_ids": [int(configured_id)]})
        methods = result.get("shipment_methods") or []
        # WARNING level is intentional: this diagnostic must be visible in
        # production logs even when application INFO logging is filtered.
        logger.warning(
            "OZON_METHOD_INFO_RAW method_id=%s response_keys=%s diagnostic=%s",
            configured_id,
            list(result.keys()) if isinstance(result, dict) else type(result).__name__,
            json.dumps(_ozon_method_diagnostic(result), ensure_ascii=False, default=str)[:12000],
        )
        method = next((row for row in methods if int(row.get("shipment_method_id") or 0) == int(configured_id)), None)
        if method is None:
            raise CarrierConfigurationError(
                f"Ozon не вернул метод отгрузки {configured_id}. Проверьте его ID в кабинете."
            )
        if str(method.get("status") or "").lower() != "active":
            raise CarrierConfigurationError(
                f"Метод отгрузки Ozon {configured_id} не активен. Проверьте его в кабинете Ozon."
            )
        dropoff = ((method.get("type") or {}).get("dropoff") or {})
        if not dropoff.get("dropoff_point_id"):
            raise CarrierConfigurationError("Настроенный метод Ozon не является методом самостоятельной отгрузки dropoff.")
        # Diagnostic only: this endpoint already fetches shipment-method/info.
        # Log provider configuration without changing any Ozon settings.
        logger.warning(
            "OZON_SHIPMENT_METHOD_INFO method_id=%s diagnostic=%s",
            configured_id,
            json.dumps(_ozon_method_diagnostic(method), ensure_ascii=False, default=str)[:12000],
        )
        return int(configured_id), method

    methods: list[dict[str, Any]] = []
    cursor: str | None = None
    # Read all pages: selecting the only result from page one would be unsafe if
    # more active methods exist on later pages. Stop early as soon as ambiguity is proven.
    for _ in range(20):
        pagination: dict[str, Any] = {"limit": 100}
        if cursor:
            pagination["cursor"] = cursor
        result = await client.shipment_method_search({
            "filters": {"statuses": ["active"]},
            "pagination": pagination,
        })
        methods.extend(result.get("shipment_methods") or [])
        cursor = result.get("next_cursor")
        active_dropoffs = [
            row for row in methods
            if str(row.get("status") or "").lower() == "active"
            and isinstance((row.get("type") or {}).get("dropoff"), dict)
            and (row.get("type") or {}).get("dropoff", {}).get("dropoff_point_id")
        ]
        if len(active_dropoffs) > 1 or not cursor:
            break
    else:
        raise CarrierConfigurationError("Не удалось полностью прочитать список методов Ozon: слишком много страниц.")
    if len(active_dropoffs) != 1:
        if not active_dropoffs:
            raise CarrierConfigurationError(
                "В кабинете Ozon не найден активный метод самостоятельной отгрузки. Создайте/активируйте метод dropoff."
            )
        raise CarrierConfigurationError(
            "В кабинете Ozon найдено несколько активных методов dropoff. Задайте OZON_SHIPMENT_METHOD_ID, чтобы выбрать нужный."
        )
    method = active_dropoffs[0]
    return int(method["shipment_method_id"]), method


async def _dispatch_ozon(
    db: AsyncSession, order: Order, shipment: Shipment,
    goods: list[dict[str, Any]], parcel: dict[str, int],
) -> dict[str, Any]:
    point = _point_snapshot(order)
    # Prefer the provider-specific Ozon ID. A generic `id` can be a local DB ID
    # in snapshots produced by older frontend builds.
    raw_delivery_point_id = (
        point.get("delivery_point_id")
        or point.get("code")
        or order.delivery_point_code_snapshot
        or point.get("id")
    )
    try:
        delivery_point_id = int(str(raw_delivery_point_id))
    except (TypeError, ValueError):
        raise CarrierConfigurationError(
            "Для выбранного ПВЗ Ozon не найден числовой delivery_point_id. Обновите каталог пунктов Ozon и выберите пункт повторно."
        )
    client = OzonDeliveryClient()

    # Verify the customer's destination PVZ against Ozon immediately before
    # checkout. The merchant's dropoff_point_id belongs to the shipment method
    # and must never be substituted for this customer delivery_point_id.
    point_meta = {
        key: point.get(key)
        for key in ("provider", "id", "delivery_point_id", "code", "name", "address")
        if point.get(key) is not None
    }
    logger.info(
        "OZON_CUSTOMER_POINT_SELECTED order_id=%s delivery_point_id=%s snapshot=%s",
        order.id, delivery_point_id,
        json.dumps(point_meta, ensure_ascii=False, default=str)[:2000],
    )
    try:
        point_info_response = await client.delivery_point_info({"delivery_point_ids": [delivery_point_id]})
    except HTTPException as exc:
        detail = str(exc.detail or exc)
        if exc.status_code == 502 and ("404" in detail or "Не найдены пункты выдачи" in detail):
            raise CarrierRequestError(
                f"Выбранный ПВЗ Ozon (ID {delivery_point_id}) больше не найден в каталоге Ozon. "
                "Обновите каталог ПВЗ на сайте и выберите пункт заново."
            ) from exc
        raise
    point_envelope = (
        point_info_response.get("result")
        if isinstance(point_info_response, dict) and isinstance(point_info_response.get("result"), dict)
        else point_info_response
    )
    point_rows = point_envelope.get("delivery_points") if isinstance(point_envelope, dict) else None
    if not isinstance(point_rows, list):
        raise CarrierRequestError(
            "Ozon не вернул сведения о выбранном ПВЗ. Отправление не создавалось; повторите попытку позже."
        )
    verified_point = next(
        (row for row in point_rows if isinstance(row, dict)
         and str(row.get("delivery_point_id")) == str(delivery_point_id)),
        None,
    )
    if verified_point is None:
        raise CarrierRequestError(
            f"Ozon не подтвердил ПВЗ с ID {delivery_point_id}. Обновите каталог ПВЗ и выберите пункт заново."
        )
    logger.info(
        "OZON_CUSTOMER_POINT_VERIFIED order_id=%s delivery_point_id=%s point_status=%s",
        order.id, delivery_point_id,
        verified_point.get("status") or verified_point.get("is_active") or "not_provided",
    )

    method_id, method = await _resolve_ozon_method(client)
    declared_value = max(Decimal("0"), _decimal(order.grand_total) - _decimal(order.delivery_total))
    dims = {
        "weight_g": parcel["weight_grams"],
        "length_mm": parcel["length_mm"],
        "width_mm": parcel["width_mm"],
        "height_mm": parcel["height_mm"],
    }
    # Ozon documents cutoff_at as a UTC planned handover time in the posting
    # request. If omitted, checkout can return a timestamp effectively equal
    # to its processing time; by the time /order/create is called it may already
    # be in the past (observed repeatedly with a 50-66 ms gap). Give checkout a
    # small forward buffer, then use the exact cutoff_at returned by Ozon for
    # /order/create. This is a safety buffer, not a claim about the dropoff
    # point's opening hours; Ozon remains authoritative for availability.
    checkout_cutoff_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat(timespec="seconds").replace("+00:00", "Z")
    checkout_request = {
        "recipient": {"phone_number": _phone(order.customer_phone_snapshot, plus=True)},
        "postings": [{
            "request_id": 1,
            "shipment_method_id": method_id,
            "cutoff_at": checkout_cutoff_at,
            "declared_value": {"amount": _money(declared_value), "currency_code": "RUB"},
            "dimensions": dims,
        }],
        "delivery": {"delivery_point": {"delivery_point_id": delivery_point_id}},
    }
    logger.warning(
        "OZON_CHECKOUT_CONTEXT order_id=%s method_id=%s method_name=%s method_status=%s "
        "method_type=%s dropoff_point_id=%s parcel=%s declared_value=%s",
        order.id, method_id, method.get("name"), method.get("status"),
        json.dumps(method.get("type") or {}, ensure_ascii=False, default=str)[:3000],
        (method.get("type") or {}).get("dropoff", {}).get("dropoff_point_id"),
        json.dumps(dims, ensure_ascii=False), _money(declared_value),
    )

    saved = shipment.recipient_snapshot or {}
    # Ozon rejects a posting when the cutoff_at from an earlier checkout has
    # expired. On an explicit retry after that validation error, obtain a new
    # checkout result instead of replaying the stale create payload.
    refresh_cutoff = bool(saved.get("ozon_cutoff_refresh_required"))
    logger.info("OZON_DISPATCH_START order_id=%s shipment_id=%s refresh_cutoff=%s saved_create_request=%s saved_idempotency_key=%s",
                order.id, shipment.id, refresh_cutoff, bool(saved.get("ozon_create_request")), bool(saved.get("ozon_idempotency_key")))
    create_request = None if refresh_cutoff else saved.get("ozon_create_request")
    idem_key = saved.get("ozon_idempotency_key") or str(uuid.uuid4())
    if refresh_cutoff:
        # A refreshed checkout produces a different create payload (new cutoff_at).
        # Ozon idempotency keys must not be reused for a changed request body:
        # the provider may replay/cache the previous validation response.
        saved = {
            **saved,
            "ozon_previous_create_request": saved.get("ozon_create_request"),
            "ozon_previous_idempotency_key": saved.get("ozon_idempotency_key"),
            "ozon_cutoff_refresh_required": False,
        }
        idem_key = str(uuid.uuid4())
    if not create_request:
        checkout_started_at = datetime.now(timezone.utc)
        logger.warning(
            "OZON_CHECKOUT_REQUEST_CONTEXT order_id=%s method_id=%s delivery_point_id=%s started_at_utc=%s payload=%s",
            order.id, method_id, delivery_point_id, checkout_started_at.isoformat(),
            json.dumps(_ozon_method_diagnostic(checkout_request), ensure_ascii=False, default=str)[:8000],
        )
        checkout_result = await client.checkout(checkout_request)
        checkout_finished_at = datetime.now(timezone.utc)
        logger.warning(
            "OZON_CHECKOUT_RESPONSE_RAW order_id=%s received_at_utc=%s latency_ms=%s response=%s",
            order.id, checkout_finished_at.isoformat(),
            round((checkout_finished_at - checkout_started_at).total_seconds() * 1000, 1),
            json.dumps(_ozon_method_diagnostic(checkout_result), ensure_ascii=False, default=str)[:16000],
        )
        results = checkout_result.get("results") or []
        result_row = next((row for row in results if row.get("request_id") == 1), results[0] if results else {})
        if result_row.get("error"):
            error = result_row.get("error")
            raise CarrierRequestError(
                "Ozon не подтвердил доступность доставки: " + str(error.get("message") or error)
            )
        checked_posting = result_row.get("posting") or {}
        cutoff_at = checked_posting.get("cutoff_at") or result_row.get("cutoff_at")
        logger.info("OZON_CHECKOUT_RESULT order_id=%s has_error=%s cutoff=%s",
                    order.id, bool(result_row.get("error")), _ozon_cutoff_diagnostic(cutoff_at))
        if not cutoff_at:
            raise CarrierRequestError("Ozon checkout не вернул cutoff_at; отправление не создавалось.")
        cutoff_diagnostic = _ozon_cutoff_diagnostic(cutoff_at)
        # Do not send a request that is already known to be invalid. Keep the
        # provider timestamp unchanged; only validate aware timestamps.
        if cutoff_diagnostic.get("delta_seconds") is not None and cutoff_diagnostic["delta_seconds"] <= 0:
            logger.error(
                "OZON_CHECKOUT_CUTOFF_EXPIRED order_id=%s shipment_id=%s diagnostics=%s",
                order.id, shipment.id, cutoff_diagnostic,
            )
            raise CarrierRequestError(
                "Ozon checkout вернул CutoffAt в прошлом. Отправление не создавалось; "
                "повторите регистрацию позже или проверьте настройки метода отгрузки Ozon."
            )
        posting = {
            "request_id": 1,
            "posting_external_id": order.order_number,
            "shipment_method_id": method_id,
            "description": ", ".join(item["name"] for item in goods)[:250],
            "declared_value": {"amount": _money(declared_value), "currency_code": "RUB"},
            "cutoff_at": cutoff_at,
            "dimensions": dims,
        }
        create_request = {
            "order_external_id": order.order_number,
            "recipient": {
                "phone_number": _phone(order.customer_phone_snapshot, plus=True),
                "full_name": order.customer_name_snapshot,
            },
            "delivery": {"delivery_point": {"delivery_point_id": delivery_point_id}},
            "postings": [posting],
        }
        saved = {
            **saved,
            "ozon_checkout_request": checkout_request,
            "ozon_checkout_response": checkout_result,
            "ozon_create_request": create_request,
            "ozon_idempotency_key": idem_key,
        }
        shipment.recipient_snapshot = saved
        shipment.sender_pickup_point_snapshot = {
            "mode": "existing_ozon_dropoff_method",
            "method_id": method_id,
            "method_name": method.get("name"),
            "dropoff_point_id": ((method.get("type") or {}).get("dropoff") or {}).get("dropoff_point_id"),
            "full_address": method.get("full_address"),
            "description": "Самостоятельная сдача в уже настроенный пункт отгрузки Ozon",
        }
        await db.commit()
    outgoing_cutoffs = [row.get("cutoff_at") for row in (create_request.get("postings") or [])]
    key_fingerprint = uuid.uuid5(uuid.NAMESPACE_URL, str(idem_key)).hex[:12]
    logger.info("OZON_CREATE_REQUEST order_id=%s idempotency_fingerprint=%s cutoff_diagnostics=%s",
                order.id, key_fingerprint, [_ozon_cutoff_diagnostic(value) for value in outgoing_cutoffs])
    result = await client.create_order(create_request, str(idem_key))
    logger.info("OZON_CREATE_SUCCESS order_id=%s response_has_order_number=%s postings_count=%s",
                order.id, bool(result.get("order_number")), len(result.get("postings") or []))
    postings = result.get("postings") or []
    posting = postings[0] if postings else {}
    provider_order_number = result.get("order_number")
    posting_number = posting.get("posting_number")
    if not provider_order_number and not posting_number:
        raise CarrierRequestError("Ozon не вернул номер заказа/отправления. Ответ сохранён, проверьте кабинет и повторите сверку.")
    return {
        "provider_shipment_id": str(provider_order_number or posting_number),
        "tracking_number": str(posting_number) if posting_number else None,
        "response": result,
        "snapshot": {
            "ozon_create_response": result,
            "ozon_posting_numbers": [row.get("posting_number") for row in postings if row.get("posting_number")],
        },
    }


async def _dispatch_cdek(
    db: AsyncSession, order: Order, shipment: Shipment,
    goods: list[dict[str, Any]], parcel: dict[str, int],
) -> dict[str, Any]:
    if not settings.cdek_shipment_point:
        raise CarrierConfigurationError("Не задан CDEK_SHIPMENT_POINT — код пункта приёма СДЭК для самостоятельной сдачи.")
    if not settings.cdek_tariff_code:
        raise CarrierConfigurationError("Не задан CDEK_TARIFF_CODE — тариф СДЭК для маршрута пункт приёма → ПВЗ.")
    if not settings.shipping_sender_name or not settings.shipping_sender_phone:
        raise CarrierConfigurationError("Для СДЭК заполните SHIPPING_SENDER_NAME и SHIPPING_SENDER_PHONE.")
    point = _point_snapshot(order)
    delivery_point = point.get("code") or order.delivery_point_code_snapshot
    if not delivery_point:
        raise CarrierConfigurationError("В заказе не сохранён код выбранного ПВЗ СДЭК.")

    saved = shipment.recipient_snapshot or {}
    request_payload = saved.get("cdek_request")
    if not request_payload:
        sender_phone = _phone(settings.shipping_sender_phone)
        recipient_phone = _phone(order.customer_phone_snapshot)
        if not sender_phone or not recipient_phone:
            raise CarrierConfigurationError("Для отправителя или получателя не задан корректный телефон.")
        package_items = []
        for item in goods:
            package_items.append({
                "name": item["name"][:255],
                "ware_key": str(item["sku"])[:100],
                "payment": {"value": 0},
                "cost": float(item["unit_price"]),
                "amount": item["quantity"],
                "weight": item["weight_grams"],
            })
        request_payload = {
            "type": 1,
            "number": order.order_number,
            "tariff_code": int(settings.cdek_tariff_code),
            "shipment_point": str(settings.cdek_shipment_point),
            "delivery_point": str(delivery_point),
            "sender": {
                "name": settings.shipping_sender_name,
                "phones": [{"number": sender_phone}],
                **({"company": settings.shipping_sender_company} if settings.shipping_sender_company else {}),
            },
            "recipient": {
                "name": order.customer_name_snapshot,
                "phones": [{"number": recipient_phone}],
            },
            "packages": [{
                "number": "1",
                "weight": parcel["weight_grams"],
                "length": parcel["length_cm"],
                "width": parcel["width_cm"],
                "height": parcel["height_cm"],
                "items": package_items,
            }],
        }
        request_payload = ensure_cdek_request_uuid(request_payload)
        saved = {**saved, "cdek_request": request_payload}
        shipment.recipient_snapshot = saved
        shipment.sender_pickup_point_snapshot = {
            "mode": "self_dropoff",
            "code": str(settings.cdek_shipment_point),
            "description": "Самостоятельная сдача в пункт приёма СДЭК",
        }
        await db.commit()
    result = await CDEKClient().create_order(request_payload)
    entity = result.get("entity") or {}
    provider_uuid = entity.get("uuid")
    if not provider_uuid:
        raise CarrierRequestError("СДЭК не вернул UUID созданного заказа.")
    return {
        "provider_shipment_id": str(provider_uuid),
        "tracking_number": str(entity.get("cdek_number") or "") or None,
        "response": result,
        "snapshot": {"cdek_response": result},
    }


async def _recover_fivepost_order(client: FivePostClient, sender_order_id: str) -> dict[str, Any] | None:
    """Recover an order after an ambiguous timeout without creating a duplicate."""
    result = await client.order_status([{"senderOrderId": sender_order_id}])
    rows = result if isinstance(result, list) else (result.get("content") or result.get("orders") or result.get("results") or [])
    for row in rows:
        if str(row.get("senderOrderId") or "") == sender_order_id:
            provider_id = row.get("orderId") or row.get("id")
            if provider_id:
                return {"provider_shipment_id": str(provider_id), "response": result, "row": row}
    return None


async def _dispatch_fivepost(
    db: AsyncSession, order: Order, shipment: Shipment,
    goods: list[dict[str, Any]], parcel: dict[str, int],
) -> dict[str, Any]:
    if not settings.fivepost_sender_location:
        raise CarrierConfigurationError("Не задан FIVEPOST_SENDER_LOCATION — partnerLocationId зарегистрированного адреса отправителя 5Post.")
    point = _point_snapshot(order)
    receiver_location = point.get("id")
    if not receiver_location:
        raise CarrierConfigurationError("У выбранного ПВЗ 5Post не сохранён UUID поля id. Выберите пункт повторно из актуального каталога 5Post.")
    try:
        uuid.UUID(str(receiver_location))
    except ValueError:
        raise CarrierConfigurationError("UUID ПВЗ 5Post некорректен: в заказе должен быть сохранён id из справочника 5Post.")

    saved = shipment.recipient_snapshot or {}
    request_payload = saved.get("fivepost_create_request")
    sender_order_id = str(order.order_number)

    # 5Post auto-generates barcodes when that mode is enabled. Older failed
    # attempts may have persisted a request containing manually supplied barcodes;
    # strip them before retrying and persist the corrected payload.
    if isinstance(request_payload, dict):
        partner_orders = request_payload.get("partnerOrders")
        if isinstance(partner_orders, list):
            sanitized_payload = {**request_payload, "partnerOrders": []}
            removed_barcodes = False
            for partner_order in partner_orders:
                if not isinstance(partner_order, dict):
                    sanitized_payload["partnerOrders"].append(partner_order)
                    continue
                clean_partner_order = {**partner_order}
                cargoes = clean_partner_order.get("cargoes")
                if isinstance(cargoes, list):
                    clean_cargoes = []
                    for cargo in cargoes:
                        if isinstance(cargo, dict):
                            clean_cargo = {**cargo}
                            if "barcodes" in clean_cargo:
                                clean_cargo.pop("barcodes", None)
                                removed_barcodes = True
                            clean_cargoes.append(clean_cargo)
                        else:
                            clean_cargoes.append(cargo)
                    clean_partner_order["cargoes"] = clean_cargoes
                sanitized_payload["partnerOrders"].append(clean_partner_order)
            if removed_barcodes:
                request_payload = sanitized_payload
                shipment.recipient_snapshot = {
                    **saved,
                    "fivepost_create_request": request_payload,
                    "fivepost_sender_order_id": sender_order_id,
                }
                await db.commit()
    if request_payload and int(shipment.auto_dispatch_attempts or 0) > 1:
        client = FivePostClient()
        recovered = await _recover_fivepost_order(client, sender_order_id)
        if recovered:
            return {
                "provider_shipment_id": recovered["provider_shipment_id"],
                "tracking_number": sender_order_id,
                "response": recovered["response"],
                "snapshot": {"fivepost_recovered_after_retry": True},
            }
    if not request_payload:
        cargo_id = "IG" + uuid.uuid4().hex
        vat_rate = int(settings.fivepost_vat_rate)
        if vat_rate not in {-1, 0, 5, 7, 10, 22}:
            raise CarrierConfigurationError("FIVEPOST_VAT_RATE должен быть одним из: -1, 0, 5, 7, 10, 22.")
        product_values = [{
            "name": item["name"][:250],
            "value": item["quantity"],
            "price": float(_decimal(item["unit_price"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            "vat": vat_rate,
            "currency": "RUB",
            **({"vendorCode": str(item["sku"])[:100]} if item.get("sku") else {}),
        } for item in goods]
        estimated_value = _decimal(order.subtotal).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        sender_created_at = order.created_at or datetime.now(timezone.utc)
        if sender_created_at.tzinfo is None:
            sender_created_at = sender_created_at.replace(tzinfo=timezone.utc)
        sender_created_at = sender_created_at.astimezone(timezone.utc)
        partner_order = {
            "senderOrderId": sender_order_id,
            "clientOrderId": sender_order_id,
            "clientName": order.customer_name_snapshot,
            "clientPhone": _phone(order.customer_phone_snapshot, plus=True),
            "senderLocation": settings.fivepost_sender_location,
            "receiverLocation": str(receiver_location),
            "undeliverableOption": "RETURN",
            "senderCreateDate": sender_created_at.isoformat().replace("+00:00", "Z"),
            "cost": {
                "deliveryCost": float(_decimal(order.delivery_total)),
                "deliveryCostCurrency": "RUB",
                "paymentValue": 0,
                "paymentCurrency": "RUB",
                "paymentType": "PREPAYMENT",
                "price": float(estimated_value),
                "priceCurrency": "RUB",
                # In the 5Post schema this amount represents the prepaid value
                # and/or discount already applied; together it brings due-at-PVZ to zero.
                "prepaymentSum": float((estimated_value + _decimal(order.delivery_total)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
            },
            "cargoes": [{
                # Barcode is intentionally omitted: 5Post generates it automatically.
                "senderCargoId": cargo_id,
                "height": parcel["height_mm"],
                "length": parcel["length_mm"],
                "width": parcel["width_mm"],
                "weight": parcel["weight_mg"],
                "price": float(estimated_value),
                "currency": "RUB",
                "productValues": product_values,
            }],
        }
        if order.customer_email_snapshot:
            partner_order["clientEmail"] = order.customer_email_snapshot
        request_payload = {"partnerOrders": [partner_order]}
        shipment.recipient_snapshot = {**saved, "fivepost_create_request": request_payload,
                                       "fivepost_sender_order_id": sender_order_id}
        shipment.sender_pickup_point_snapshot = {
            "mode": "self_dropoff_supply",
            "sender_location_code": settings.fivepost_sender_location,
            "warehouse_id": settings.fivepost_warehouse_id,
            "dropoff_point_id": settings.fivepost_dropoff_point_id,
            "description": "Самостоятельная сдача заказа в составе поставки 5Post",
        }
        await db.commit()
    result = await FivePostClient().create_orders(request_payload)
    rows = result if isinstance(result, list) else (result.get("partnerOrders") or result.get("results") or [])
    created = next((row for row in rows if str(row.get("senderOrderId") or "") == sender_order_id), rows[0] if len(rows) == 1 else {})
    provider_id = created.get("orderId") or created.get("id")
    if created.get("alreadyCreated") is True:
        raise CarrierRequestError(
            "5Post сообщил о конфликте senderOrderId (alreadyCreated=true). Проверьте существующий заказ по этому номеру; автоматическая повторная регистрация остановлена."
        )
    if created.get("created") is not True:
        errors = created.get("errors") or created.get("error") or created.get("message") or created
        raise CarrierRequestError("5Post не подтвердил создание заказа (created != true): " + str(errors)[:1200])
    if not provider_id:
        raise CarrierRequestError("5Post вернул created=true, но не вернул orderId созданного заказа.")
    returned_sender_id = str(created.get("senderOrderId") or "")
    if returned_sender_id and returned_sender_id != sender_order_id:
        raise CarrierRequestError(
            f"5Post вернул senderOrderId {returned_sender_id}, который не совпадает с заказом {sender_order_id}."
        )
    return {
        "provider_shipment_id": str(provider_id),
        "tracking_number": sender_order_id,
        "response": result,
        "snapshot": {"fivepost_create_response": result, "fivepost_sender_order_id": sender_order_id},
    }


async def dispatch_paid_order(db: AsyncSession, order_id: uuid.UUID | str) -> dict[str, Any] | None:
    """Send the paid order to its selected carrier; failures stay visible and retryable."""
    try:
        parsed = uuid.UUID(str(order_id))
    except ValueError:
        return None
    order = await db.scalar(select(Order).where(Order.id == parsed).with_for_update())
    if order is None or order.payment_status != PaymentStatus.SUCCEEDED or order.status in TERMINAL_ORDER_STATUSES:
        return None
    provider = str(order.delivery_provider or "").lower()
    if provider == "fivepost":
        provider = "5post"
    provider_values = [provider, "fivepost"] if provider == "5post" else [provider]
    shipment = await db.scalar(select(Shipment).where(
        Shipment.order_id == order.id, Shipment.provider.in_(provider_values)
    ).with_for_update())
    if shipment is None:
        shipment = await enqueue_paid_order_dispatch(db, order)
        if shipment is None:
            return None
    elif shipment.provider != provider:
        shipment.provider = provider
    if shipment.provider_shipment_id and shipment.auto_dispatch_status == "succeeded":
        return {"status": "succeeded", "shipment_id": str(shipment.id), "reused": True}
    if shipment.auto_dispatch_status == "needs_configuration":
        return {"status": "needs_configuration", "shipment_id": str(shipment.id),
                "error": shipment.auto_dispatch_error, "reused": True}
    if shipment.auto_dispatch_status == "failed":
        attempts = int(shipment.auto_dispatch_attempts or 0)
        if attempts >= 5:
            return {"status": "failed", "shipment_id": str(shipment.id),
                    "error": shipment.auto_dispatch_error, "reused": True}
        updated = shipment.auto_dispatch_updated_at
        if updated and updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        retry_delays = {1: 60, 2: 5 * 60, 3: 15 * 60, 4: 30 * 60}
        delay = retry_delays.get(attempts, 60)
        if updated and datetime.now(timezone.utc) - updated < timedelta(seconds=delay):
            return {"status": "failed", "shipment_id": str(shipment.id),
                    "error": shipment.auto_dispatch_error, "retry_after_seconds": delay}
    if shipment.auto_dispatch_status == "processing":
        updated = shipment.auto_dispatch_updated_at
        if updated and updated.tzinfo is None:
            updated = updated.replace(tzinfo=timezone.utc)
        if updated and datetime.now(timezone.utc) - updated < timedelta(minutes=10):
            return {"status": "processing", "shipment_id": str(shipment.id), "reused": True}
    if shipment.auto_dispatch_attempts >= 5 and shipment.auto_dispatch_status == "failed":
        return {"status": "failed", "shipment_id": str(shipment.id), "error": shipment.auto_dispatch_error}

    shipment.auto_dispatch_status = "processing"
    shipment.auto_dispatch_attempts = int(shipment.auto_dispatch_attempts or 0) + 1
    shipment.auto_dispatch_error = None
    shipment.auto_dispatch_updated_at = datetime.now(timezone.utc)
    await db.commit()

    try:
        goods, parcel = await _load_order_goods(db, order)
        if provider == "ozon":
            result = await _dispatch_ozon(db, order, shipment, goods, parcel)
        elif provider == "cdek":
            result = await _dispatch_cdek(db, order, shipment, goods, parcel)
        elif provider == "5post":
            result = await _dispatch_fivepost(db, order, shipment, goods, parcel)
        else:
            raise CarrierConfigurationError(f"Неизвестный перевозчик в заказе: {provider or 'не задан'}.")
        shipment.provider_shipment_id = result["provider_shipment_id"]
        shipment.tracking_number = result.get("tracking_number")
        shipment.status = ShipmentStatus.CREATED
        shipment.recipient_snapshot = {
            **(shipment.recipient_snapshot or {}),
            **(result.get("snapshot") or {}),
        }
        shipment.auto_dispatch_status = "succeeded"
        shipment.auto_dispatch_error = None
        shipment.auto_dispatch_updated_at = datetime.now(timezone.utc)
        await db.commit()
        return {"status": "succeeded", "shipment_id": str(shipment.id),
                "provider_shipment_id": shipment.provider_shipment_id,
                "tracking_number": shipment.tracking_number}
    except CarrierConfigurationError as exc:
        shipment.auto_dispatch_status = "needs_configuration"
        shipment.auto_dispatch_error = str(exc)[:2000]
        shipment.auto_dispatch_updated_at = datetime.now(timezone.utc)
        await db.commit()
        return {"status": "needs_configuration", "shipment_id": str(shipment.id), "error": str(exc)}
    except Exception as exc:
        # Do not let a carrier outage roll back a confirmed YooKassa payment.
        from fastapi import HTTPException
        detail = exc.detail if isinstance(exc, HTTPException) else str(exc)
        detail_text = str(detail)
        if provider == "ozon":
            logger.exception("OZON_DISPATCH_FAILED order_id=%s shipment_id=%s error_type=%s detail=%s",
                             order.id, shipment.id, type(exc).__name__, detail_text[:1000])
            lowered_detail = detail_text.lower()
            if "cutoffat" in lowered_detail and ("в прошлом" in lowered_detail or "past" in lowered_detail):
                current_snapshot = shipment.recipient_snapshot or {}
                shipment.recipient_snapshot = {
                    **current_snapshot,
                    "ozon_cutoff_refresh_required": True,
                }
                logger.error(
                    "OZON_CUTOFF_REFRESH_MARKED order_id=%s shipment_id=%s "
                    "refresh_required=%s saved_create_cutoffs=%s",
                    order.id, shipment.id, True,
                    [
                        _ozon_cutoff_diagnostic(row.get("cutoff_at"))
                        for row in (current_snapshot.get("ozon_create_request") or {}).get("postings", [])
                        if isinstance(row, dict)
                    ],
                )
        shipment.auto_dispatch_status = "failed"
        shipment.auto_dispatch_error = detail_text[:2000]
        shipment.auto_dispatch_updated_at = datetime.now(timezone.utc)
        await db.commit()
        if provider == "ozon":
            logger.info(
                "OZON_DISPATCH_FAILURE_COMMITTED order_id=%s shipment_id=%s "
                "refresh_required=%s attempts=%s",
                order.id, shipment.id,
                bool((shipment.recipient_snapshot or {}).get("ozon_cutoff_refresh_required")),
                shipment.auto_dispatch_attempts,
            )
        return {"status": "failed", "shipment_id": str(shipment.id), "error": str(detail)[:2000]}


async def create_fivepost_dropoff_supply(
    db: AsyncSession,
    shipment_ids: list[str],
    shipment_date: datetime,
) -> dict[str, Any]:
    if not settings.fivepost_warehouse_id:
        raise CarrierConfigurationError("Не задан FIVEPOST_WAREHOUSE_ID — UUID склада партнёра 5Post, возвращённый POST /api/v1/warehouse.")
    try:
        uuid.UUID(str(settings.fivepost_warehouse_id))
    except ValueError:
        raise CarrierConfigurationError("FIVEPOST_WAREHOUSE_ID должен быть UUID склада партнёра 5Post.")
    if not settings.fivepost_dropoff_point_id:
        raise CarrierConfigurationError("Не задан FIVEPOST_DROPOFF_POINT_ID — UUID пункта приёма 5Post для самопривоза.")
    try:
        uuid.UUID(str(settings.fivepost_dropoff_point_id))
    except ValueError:
        raise CarrierConfigurationError("FIVEPOST_DROPOFF_POINT_ID должен быть UUID пункта приёма 5Post.")
    if shipment_date.tzinfo is None:
        raise CarrierConfigurationError("Для даты поставки 5Post необходим часовой пояс. Укажите дату со смещением UTC.")
    if shipment_date.astimezone(timezone.utc) <= datetime.now(timezone.utc):
        raise CarrierConfigurationError("Дата самопривоза 5Post должна быть в будущем.")
    if not shipment_ids:
        raise CarrierConfigurationError("Укажите хотя бы одно зарегистрированное отправление 5Post для поставки.")

    parsed_ids: list[uuid.UUID] = []
    for value in shipment_ids:
        try:
            parsed_ids.append(uuid.UUID(str(value)))
        except ValueError:
            raise CarrierConfigurationError("Некорректный внутренний ID отправления.")
    shipments = (await db.execute(
        select(Shipment).where(Shipment.id.in_(parsed_ids)).with_for_update()
    )).scalars().all()
    if len(parsed_ids) != len(set(parsed_ids)):
        raise CarrierConfigurationError("В списке отправлений есть повторяющиеся ID.")
    if len(shipments) != len(parsed_ids):
        raise CarrierConfigurationError("Одно или несколько отправлений не найдены.")
    if any(row.provider != "5post" or row.auto_dispatch_status != "succeeded" or not row.provider_shipment_id for row in shipments):
        raise CarrierConfigurationError("В поставку можно включать только успешно зарегистрированные заказы 5Post.")
    for row in shipments:
        try:
            uuid.UUID(str(row.provider_shipment_id))
        except (TypeError, ValueError):
            raise CarrierConfigurationError("5Post не вернул UUID заказа. Такое отправление нельзя добавить в поставку.")

    for row in shipments:
        supply_submission = (row.recipient_snapshot or {}).get("fivepost_supply_submission_status")
        if supply_submission in {"processing", "unknown"} and not (row.recipient_snapshot or {}).get("fivepost_supply_id"):
            raise CarrierRequestError(
                "Предыдущий запрос поставки 5Post не получил однозначного подтверждения. Сначала проверьте поставку в кабинете 5Post; повторная отправка может создать дубликат."
            )

    existing_supply_ids = {
        str((row.recipient_snapshot or {}).get("fivepost_supply_id") or "") for row in shipments
    }
    existing_supply_ids.discard("")
    if existing_supply_ids:
        if len(existing_supply_ids) == 1 and all(
            str((row.recipient_snapshot or {}).get("fivepost_supply_id") or "") in existing_supply_ids
            for row in shipments
        ):
            return {"supply_id": next(iter(existing_supply_ids)), "reused": True}
        raise CarrierConfigurationError(
            "Часть выбранных отправлений уже входит в другую поставку 5Post. Создайте отдельную поставку для оставшихся заказов."
        )

    payload = {
        "shipmentDate": shipment_date.isoformat(),
        # For partnerSupply, partnerLocationId is the UUID of the registered
        # 5Post partner warehouse. The seller's textual partnerLocationId
        # (FIVEPOST_SENDER_LOCATION) is used as senderLocation when creating orders.
        "partnerLocationId": str(settings.fivepost_warehouse_id),
        "deliveryLocationId": settings.fivepost_dropoff_point_id,
        "orders": [row.provider_shipment_id for row in shipments],
    }
    # Persist the request before leaving for 5Post; an ambiguous response must
    # be reconciled in the carrier account rather than blindly submitting again.
    for row in shipments:
        row.recipient_snapshot = {
            **(row.recipient_snapshot or {}),
            "fivepost_supply_request": payload,
            "fivepost_supply_submission_status": "processing",
        }
    await db.commit()
    try:
        result = await FivePostClient().create_partner_supply(payload, "dropoff")
    except Exception as exc:
        for row in shipments:
            row.recipient_snapshot = {
                **(row.recipient_snapshot or {}),
                "fivepost_supply_submission_status": "unknown",
                "fivepost_supply_error": str(getattr(exc, "detail", exc))[:1500],
            }
        await db.commit()
        raise CarrierRequestError(
            "Не удалось однозначно подтвердить создание поставки 5Post. Проверьте раздел поставок в кабинете 5Post перед повторной отправкой."
        ) from exc
    supply_id = result.get("id")
    if not supply_id:
        for row in shipments:
            row.recipient_snapshot = {
                **(row.recipient_snapshot or {}),
                "fivepost_supply_submission_status": "unknown",
                "fivepost_supply_error": "5Post не вернул ID поставки.",
            }
        await db.commit()
        raise CarrierRequestError("5Post не вернул ID поставки. Проверьте личный кабинет 5Post перед повторной отправкой.")
    for row in shipments:
        row.recipient_snapshot = {
            **(row.recipient_snapshot or {}),
            "fivepost_supply_id": str(supply_id),
            "fivepost_supply_number": str(result.get("number") or "") or None,
            "fivepost_supply_status": str(result.get("status") or "DRAFT"),
            "fivepost_supply_response": result,
            "fivepost_supply_submission_status": "succeeded",
        }
        row.sender_pickup_point_snapshot = {
            **(row.sender_pickup_point_snapshot or {}),
            "mode": "self_dropoff_supply",
            "partner_location_id": str(settings.fivepost_warehouse_id),
            "sender_location_code": settings.fivepost_sender_location,
            "warehouse_id": settings.fivepost_warehouse_id,
            "dropoff_point_id": settings.fivepost_dropoff_point_id,
            "description": "Поставка 5Post создана для самостоятельной сдачи",
        }
    await db.commit()
    return {"supply_id": str(supply_id), "number": result.get("number"), "status": result.get("status"), "provider_data": result}
