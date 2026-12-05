import re
import uuid
import asyncio
import time
import json
import sqlite3
from pathlib import Path
import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_deps import require_permission
from app.db import get_db
from app.models.entities import (
    Order, OrderStatus, OrderStatusHistory, Shipment, ShipmentEvent, ShipmentStatus,
    OrderItem, Product,
)
from app.schemas.shipping import (
    ShipmentCreate,
    ShipmentStatusUpdate,
    CDEKCreateRequest,
)
from app.services.shipping import normalize_provider, validate_shipment_transition
from app.services.cdek import CDEKClient, ensure_cdek_request_uuid
from app.services.ozon_delivery import OzonDeliveryClient
from app.services.fivepost import FivePostClient
from app.services.carrier_status import carrier_status_to_internal
from app.core.config import settings
from app.services.carrier_dispatch import (
    CarrierConfigurationError, CarrierRequestError, create_fivepost_dropoff_supply,
    dispatch_paid_order, enqueue_paid_order_dispatch,
)
from fastapi import Body, Header, Request, Query
from fastapi.responses import JSONResponse
from datetime import datetime, timezone
import hashlib

router = APIRouter(prefix="/admin", tags=["admin-shipping"])


@router.get("/orders/{order_id}/shipments/prepare", dependencies=[Depends(require_permission("orders.fulfill"))])
async def prepare_shipment_data(order_id: str, db: AsyncSession = Depends(get_db)):
    """Return normalized order/sender/parcel data for staff to create a carrier shipment."""
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.get(Order, oid)
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _assert_order_can_ship(order)
    items = (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id).order_by(OrderItem.created_at))).scalars().all()
    product_ids = [x.product_id for x in items if x.product_id]
    products = (await db.execute(select(Product).where(Product.id.in_(product_ids)))).scalars().all() if product_ids else []
    product_map = {x.id: x for x in products}
    packed_items = []
    missing_dimensions = []
    total_weight = 0
    box_length = box_width = box_height = 0
    for item in items:
        product = product_map.get(item.product_id) if item.product_id else None
        weight = product.weight_grams if product else None
        length = float(product.length_cm) if product and product.length_cm is not None else None
        width = float(product.width_cm) if product and product.width_cm is not None else None
        height = float(product.height_cm) if product and product.height_cm is not None else None
        if not weight or not length or not width or not height:
            missing_dimensions.append({"product_id": str(item.product_id) if item.product_id else None,
                "name": item.product_name_snapshot, "article": item.article_snapshot,
                "missing": [key for key, value in (("weight_grams", weight), ("length_cm", length), ("width_cm", width), ("height_cm", height)) if not value]})
        else:
            total_weight += int(weight) * item.quantity
            # Conservative simple stack estimate: same orientation, items stacked by height.
            box_length = max(box_length, length)
            box_width = max(box_width, width)
            box_height += height * item.quantity
        packed_items.append({"product_id": str(item.product_id) if item.product_id else None,
            "name": item.product_name_snapshot, "sku": item.article_snapshot,
            "quantity": item.quantity, "unit_price": str(item.unit_price),
            "weight_grams": weight, "length_cm": length, "width_cm": width, "height_cm": height})
    sender = {
        "company": settings.shipping_sender_company, "name": settings.shipping_sender_name,
        "phone": settings.shipping_sender_phone, "email": settings.shipping_sender_email,
        "postal_code": settings.shipping_sender_postal_code, "region": settings.shipping_sender_region,
        "city": settings.shipping_sender_city, "address": settings.shipping_sender_address,
        "warehouse_code": settings.shipping_sender_warehouse_code,
    }
    # For handover at a carrier pickup point, our own warehouse address is not
    # required. Only sender identity/contact fields are required for preparation.
    # Postal code/region/city/address/warehouse code remain optional metadata;
    # the selected handover point is stored separately on the shipment.
    required_sender_fields = ("name", "phone")
    missing_sender = [k for k in required_sender_fields if not sender.get(k)]
    recipient_address = order.delivery_address_snapshot or {}
    if isinstance(recipient_address, str):
        try: recipient_address = json.loads(recipient_address)
        except Exception: recipient_address = {"raw": recipient_address}
    return {
        "order_id": str(order.id), "order_number": order.order_number,
        "provider_selected_at_checkout": order.delivery_provider,
        "payment_status": order.payment_status.value,
        "recipient": {"name": order.customer_name_snapshot, "phone": order.customer_phone_snapshot,
            "email": order.customer_email_snapshot, "pickup_point_code": order.delivery_point_code_snapshot,
            "delivery_address": recipient_address},
        "sender": sender,
        "sender_handover": {
            "mode": "pickup_point",
            "selected": False,
            "required_for_carrier_request": True,
            "description": "Выберите ПВЗ сдачи отправления в CRM и передайте его данные в sender_pickup_point_snapshot. Адрес собственного склада не требуется.",
        },
        "items": packed_items,
        "parcel_estimate": {"weight_grams": total_weight if not missing_dimensions else None,
            "length_cm": round(box_length, 2) if not missing_dimensions else None,
            "width_cm": round(box_width, 2) if not missing_dimensions else None,
            "height_cm": round(box_height, 2) if not missing_dimensions else None,
            "packing_method": "stack_by_height_estimate"},
        "ready_for_carrier_request": not missing_dimensions and not missing_sender,
        "missing_product_dimensions": missing_dimensions,
        "missing_sender_fields": missing_sender,
        "note": "Параметры посылки рассчитаны как предварительная укладка стопкой; перед созданием отправления проверьте фактическую упаковку и требования выбранного перевозчика.",
    }


@router.post("/orders/{order_id}/shipments", dependencies=[Depends(require_permission("orders.fulfill"))])
async def create_shipment(order_id: str, body: ShipmentCreate, db: AsyncSession = Depends(get_db)):
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == oid).with_for_update())
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.payment_status.value != "succeeded":
        raise HTTPException(status_code=409, detail="Нельзя отправить неоплаченный заказ")
    if order.status in {OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK, OrderStatus.COMPLETED}:
        raise HTTPException(status_code=409, detail="Заказ не допускает создание отправления")
    provider = normalize_provider(body.provider)
    shipment = Shipment(
        order_id=order.id,
        provider=provider,
        provider_shipment_id=body.provider_shipment_id,
        tracking_number=body.tracking_number,
        cost=body.cost,
        recipient_snapshot=body.recipient_snapshot,
        sender_pickup_point_snapshot=body.sender_pickup_point_snapshot,
        status=ShipmentStatus.CREATED,
    )
    db.add(shipment)
    # Shipment creation does not skip the store's CRM stages. Staff moves the
    # order to PACKED and IN_TRANSIT; carrier events can then advance it to pickup.
    await db.commit()
    await db.refresh(shipment)
    return {
        "id": str(shipment.id), "order_id": str(shipment.order_id),
        "provider": shipment.provider, "status": shipment.status.value,
        "tracking_number": shipment.tracking_number,
    }


@router.get("/orders/{order_id}/shipments", dependencies=[Depends(require_permission("orders.fulfill"))])
async def list_shipments(order_id: str, db: AsyncSession = Depends(get_db)):
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    if await db.get(Order, oid) is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    rows = (await db.execute(
        select(Shipment).where(Shipment.order_id == oid).order_by(Shipment.created_at.desc())
    )).scalars().all()
    return [{
        "id": str(x.id), "provider": x.provider, "provider_shipment_id": x.provider_shipment_id,
        "tracking_number": x.tracking_number, "status": x.status.value, "cost": str(x.cost) if x.cost is not None else None,
        "sender_pickup_point_snapshot": x.sender_pickup_point_snapshot,
    } for x in rows]


@router.post("/shipments/{shipment_id}/events", dependencies=[Depends(require_permission("orders.fulfill"))])
async def add_shipment_event(shipment_id: str, body: ShipmentStatusUpdate, db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    shipment = await db.scalar(select(Shipment).where(Shipment.id == sid).with_for_update())
    if shipment is None:
        raise HTTPException(status_code=404, detail="Отправление не найдено")

    if body.provider_event_id:
        duplicate = await db.scalar(select(ShipmentEvent).where(
            ShipmentEvent.provider_event_id == body.provider_event_id
        ))
        if duplicate:
            return {"accepted": True, "duplicate": True, "shipment_status": shipment.status.value}

    validate_shipment_transition(shipment.status, body.status)
    event = ShipmentEvent(
        shipment_id=shipment.id,
        provider_event_id=body.provider_event_id,
        provider_status=body.provider_status,
        normalized_status=body.status.value,
        description=body.description,
        location=body.location,
        event_time=body.event_time,
        payload=body.payload,
    )
    db.add(event)
    shipment.status = body.status

    # Shipping handover is not the same as customer receipt. Only this explicit
    # DELIVERED status should represent carrier-confirmed receipt by the recipient.
    order = await db.scalar(select(Order).where(Order.id == shipment.order_id).with_for_update())
    if body.status in {ShipmentStatus.HANDED_OVER, ShipmentStatus.IN_TRANSIT}:
        if order.status in {
            OrderStatus.PAID, OrderStatus.PROCESSING, OrderStatus.PACKED,
            OrderStatus.READY_TO_SHIP, OrderStatus.SHIPPED,
        }:
            old = order.status.value
            order.status = OrderStatus.IN_TRANSIT
            if old != order.status.value:
                db.add(OrderStatusHistory(
                    order_id=order.id, old_status=old, new_status=order.status.value,
                    comment=f"Перевозчик {shipment.provider}: отправление в пути",
                ))
    elif body.status == ShipmentStatus.READY_FOR_PICKUP:
        if order.status in {
            OrderStatus.PAID, OrderStatus.PROCESSING, OrderStatus.PACKED,
            OrderStatus.IN_TRANSIT, OrderStatus.READY_TO_SHIP, OrderStatus.SHIPPED,
        }:
            old = order.status.value
            order.status = OrderStatus.READY_FOR_PICKUP
            if old != order.status.value:
                db.add(OrderStatusHistory(
                    order_id=order.id, old_status=old, new_status=order.status.value,
                    comment=f"Пункт выдачи {shipment.provider} сообщил о готовности к получению",
                ))
    elif body.status == ShipmentStatus.DELIVERED:
        # Do not mark the order completed here. A separate fulfillment command
        # creates the fiscal prepayment-offset receipt and then closes the order.
        db.add(OrderStatusHistory(
            order_id=order.id,
            old_status=order.status.value,
            new_status=order.status.value,
            comment=f"Перевозчик подтвердил вручение получателю ({shipment.provider}); требуется фискализация зачёта предоплаты",
        ))
    await db.commit()
    return {"accepted": True, "duplicate": False, "shipment_status": shipment.status.value,
            "order_status": order.status.value}


@router.get("/shipments/{shipment_id}/events", dependencies=[Depends(require_permission("orders.fulfill"))])
async def list_shipment_events(shipment_id: str, db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    if await db.get(Shipment, sid) is None:
        raise HTTPException(status_code=404, detail="Отправление не найдено")
    rows = (await db.execute(
        select(ShipmentEvent).where(ShipmentEvent.shipment_id == sid).order_by(ShipmentEvent.created_at)
    )).scalars().all()
    return [{
        "id": str(x.id), "provider_event_id": x.provider_event_id,
        "provider_status": x.provider_status, "status": x.normalized_status,
        "description": x.description, "location": x.location,
        "event_time": x.event_time.isoformat() if x.event_time else None,
    } for x in rows]


@router.post("/orders/{order_id}/shipments/cdek", dependencies=[Depends(require_permission("orders.fulfill"))])
async def create_cdek_shipment(order_id: str, body: CDEKCreateRequest, db: AsyncSession = Depends(get_db)):
    """Create an actual CDEK order. The payload follows the official CDEK API v2 schema."""
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == oid).with_for_update())
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.payment_status.value != "succeeded":
        raise HTTPException(status_code=409, detail="Нельзя отправить неоплаченный заказ")
    if order.status in {OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK, OrderStatus.COMPLETED}:
        raise HTTPException(status_code=409, detail="Заказ не допускает создание отправления")

    # One CDEK shipment per order in this first adapter iteration.
    existing = await db.scalar(select(Shipment).where(
        Shipment.order_id == order.id, Shipment.provider == "cdek"
    ).with_for_update())
    if existing and existing.provider_shipment_id:
        return {
            "shipment_id": str(existing.id),
            "provider": "cdek",
            "provider_order_uuid": existing.provider_shipment_id,
            "tracking_number": existing.tracking_number,
            "reused": True,
        }

    if existing is None:
        request_payload = ensure_cdek_request_uuid(body.cdek_payload)
        existing = Shipment(
            order_id=order.id, provider="cdek", status=ShipmentStatus.CREATED,
            tracking_number=body.tracking_number,
            recipient_snapshot={"cdek_request": request_payload},
            sender_pickup_point_snapshot=body.sender_pickup_point_snapshot,
        )
        db.add(existing)
        await db.commit()
        await db.refresh(existing)
    else:
        # Reuse the exact request UUID and payload after an ambiguous network failure.
        # CDEK's request UUID is the client-side correlation/idempotency identifier.
        request_payload = ensure_cdek_request_uuid(
            body.cdek_payload,
            (existing.recipient_snapshot or {}).get("cdek_request"),
        )
        if body.sender_pickup_point_snapshot is not None:
            existing.sender_pickup_point_snapshot = body.sender_pickup_point_snapshot
        existing.recipient_snapshot = {
            **(existing.recipient_snapshot or {}),
            "cdek_request": request_payload,
        }
        await db.commit()

    try:
        result = await CDEKClient().create_order(request_payload)
    except HTTPException:
        raise
    entity = result.get("entity") or {}
    provider_uuid = entity.get("uuid")
    if not provider_uuid:
        raise HTTPException(status_code=502, detail="СДЭК не вернул UUID созданного заказа")
    existing.provider_shipment_id = str(provider_uuid)
    existing.tracking_number = body.tracking_number or str(entity.get("cdek_number") or "") or None
    existing.recipient_snapshot = {
        **(existing.recipient_snapshot or {}),
        "cdek_response": result,
    }
    existing.status = ShipmentStatus.LABEL_CREATED
    await db.commit()
    return {
        "shipment_id": str(existing.id),
        "provider": "cdek",
        "provider_order_uuid": existing.provider_shipment_id,
        "tracking_number": existing.tracking_number,
        "status": existing.status.value,
        "reused": False,
    }


@router.post("/shipments/{shipment_id}/cdek/refresh", dependencies=[Depends(require_permission("orders.fulfill"))])
async def refresh_cdek_shipment(shipment_id: str, db: AsyncSession = Depends(get_db)):
    """Fetch current CDEK order data. Mapping to a final customer-delivery status is manual."""
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    shipment = await db.scalar(select(Shipment).where(
        Shipment.id == sid, Shipment.provider == "cdek"
    ).with_for_update())
    if shipment is None:
        raise HTTPException(status_code=404, detail="Отправление СДЭК не найдено")
    if not shipment.provider_shipment_id:
        raise HTTPException(status_code=409, detail="У отправления пока нет UUID заказа СДЭК")
    result = await CDEKClient().get_order(shipment.provider_shipment_id)
    shipment.recipient_snapshot = {
        **(shipment.recipient_snapshot or {}),
        "cdek_last_status_response": result,
    }
    await db.commit()
    return {
        "shipment_id": str(shipment.id),
        "provider_order_uuid": shipment.provider_shipment_id,
        "provider_data": result,
        "note": "Статус перевозчика сохранён; нормализованный статус не меняется автоматически до настройки точного mapping по ответу вашего договора/API",
    }


def _assert_order_can_ship(order: Order) -> None:
    if order.payment_status.value != "succeeded":
        raise HTTPException(status_code=409, detail="Нельзя создать отправление для неоплаченного заказа")
    if order.status in {OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK, OrderStatus.COMPLETED}:
        raise HTTPException(status_code=409, detail="Заказ не допускает создание отправления")


async def _store_carrier_event(db: AsyncSession, shipment: Shipment, provider: str,
                               raw_status: str, normalized: ShipmentStatus | None,
                               payload: dict, event_time: datetime | None = None,
                               event_id: str | None = None):
    if event_id:
        duplicate = await db.scalar(select(ShipmentEvent).where(ShipmentEvent.provider_event_id == event_id))
        if duplicate:
            return False
    target = normalized or shipment.status
    if target != shipment.status and target not in {ShipmentStatus.DELIVERED, ShipmentStatus.CANCELLED}:
        try:
            validate_shipment_transition(shipment.status, target)
        except HTTPException:
            # Preserve raw provider state even when the carrier skipped an intermediate status.
            target = shipment.status
    db.add(ShipmentEvent(
        shipment_id=shipment.id,
        provider_event_id=event_id,
        provider_status=raw_status,
        normalized_status=target.value,
        description=f"Статус от {provider}: {raw_status}",
        event_time=event_time,
        payload=payload,
    ))
    shipment.status = target
    if target in {ShipmentStatus.HANDED_OVER, ShipmentStatus.IN_TRANSIT, ShipmentStatus.READY_FOR_PICKUP}:
        order = await db.scalar(select(Order).where(Order.id == shipment.order_id).with_for_update())
        if order and order.status in {OrderStatus.PAID, OrderStatus.PROCESSING, OrderStatus.READY_TO_SHIP}:
            old = order.status.value
            order.status = OrderStatus.SHIPPED
            db.add(OrderStatusHistory(order_id=order.id, old_status=old,
                new_status=order.status.value, comment=f"Служба доставки {provider}: {raw_status}"))
    elif target == ShipmentStatus.DELIVERED:
        order = await db.scalar(select(Order).where(Order.id == shipment.order_id).with_for_update())
        if order:
            db.add(OrderStatusHistory(order_id=order.id, old_status=order.status.value,
                new_status=order.status.value,
                comment=f"{provider}: перевозчик подтвердил вручение; требуется фискализация зачёта предоплаты"))
    return True


@router.post("/delivery/ozon/check-client", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_check_client(payload: dict = Body(...)):
    return await OzonDeliveryClient().check_client(payload)


@router.post("/delivery/ozon/points", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_delivery_points(payload: dict = Body(...)):
    return await OzonDeliveryClient().list_delivery_points(payload)


@router.post("/delivery/ozon/points/check-availability", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_check_points(payload: dict = Body(...)):
    return await OzonDeliveryClient().check_delivery_points(payload)


@router.post("/delivery/ozon/location", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_delivery_location(payload: dict = Body(...)):
    return await OzonDeliveryClient().delivery_location(payload)


@router.post("/delivery/ozon/dropoff-points/search", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_dropoff_search(payload: dict = Body(...)):
    return await OzonDeliveryClient().dropoff_search(payload)


@router.post("/delivery/ozon/dropoff-points/info", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_dropoff_info(payload: dict = Body(...)):
    return await OzonDeliveryClient().dropoff_info(payload)


@router.post("/delivery/ozon/return-points/search", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_return_point_search(payload: dict = Body(...)):
    return await OzonDeliveryClient().return_point_search(payload)


@router.post("/delivery/ozon/return-points/info", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_return_point_info(payload: dict = Body(...)):
    return await OzonDeliveryClient().return_point_info(payload)


@router.post("/delivery/ozon/shipment-methods/create", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_shipment_method_create(payload: dict = Body(...)):
    return await OzonDeliveryClient().shipment_method_create(payload)


@router.post("/delivery/ozon/shipment-methods/search", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_shipment_method_search(payload: dict = Body(...)):
    return await OzonDeliveryClient().shipment_method_search(payload)


@router.post("/delivery/ozon/shipment-methods/info", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_shipment_method_info(payload: dict = Body(...)):
    return await OzonDeliveryClient().shipment_method_info(payload)


@router.post("/delivery/ozon/shipment-methods/update", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_shipment_method_update(payload: dict = Body(...)):
    return await OzonDeliveryClient().shipment_method_update(payload)


@router.post("/delivery/ozon/shipment-methods/delete", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_shipment_method_delete(payload: dict = Body(...)):
    return await OzonDeliveryClient().shipment_method_delete(payload)


@router.post("/orders/{order_id}/shipments/ozon/checkout", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_checkout(order_id: str, payload: dict = Body(...), db: AsyncSession = Depends(get_db)):
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == oid).with_for_update())
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _assert_order_can_ship(order)
    return await OzonDeliveryClient().checkout(payload)


@router.post("/orders/{order_id}/shipments/ozon", dependencies=[Depends(require_permission("orders.fulfill"))])
async def create_ozon_shipment(order_id: str, body: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """Create Ozon Delivery order. body: {payload: provider-native JSON, idempotency_key?: UUID}."""
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == oid).with_for_update())
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _assert_order_can_ship(order)
    sender_pickup_point_snapshot = body.get("sender_pickup_point_snapshot")
    payload = body.get("payload", body)
    if isinstance(payload, dict) and "sender_pickup_point_snapshot" in payload:
        payload = {k: v for k, v in payload.items() if k != "sender_pickup_point_snapshot"}
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="payload должен быть JSON-объектом")
    payload.setdefault("order_external_id", order.order_number)
    existing = await db.scalar(select(Shipment).where(
        Shipment.order_id == order.id, Shipment.provider == "ozon"
    ).with_for_update())
    if existing and existing.provider_shipment_id:
        return {"shipment_id": str(existing.id), "provider_order_number": existing.provider_shipment_id,
                "tracking_number": existing.tracking_number, "reused": True}
    if existing is None:
        key = body.get("idempotency_key") or str(uuid.uuid4())
        try:
            key = str(uuid.UUID(str(key)))
        except ValueError:
            raise HTTPException(status_code=422, detail="idempotency_key должен быть UUID")
        existing = Shipment(order_id=order.id, provider="ozon", status=ShipmentStatus.CREATED,
            recipient_snapshot={"ozon_create_request": payload, "ozon_idempotency_key": key},
            sender_pickup_point_snapshot=sender_pickup_point_snapshot)
        db.add(existing)
        await db.commit()
        await db.refresh(existing)
    else:
        saved = existing.recipient_snapshot or {}
        payload = saved.get("ozon_create_request", payload)
        key = saved.get("ozon_idempotency_key") or body.get("idempotency_key") or str(uuid.uuid4())
        try:
            key = str(uuid.UUID(str(key)))
        except ValueError:
            raise HTTPException(status_code=422, detail="idempotency_key должен быть UUID")
        existing.recipient_snapshot = {**saved, "ozon_idempotency_key": key}
        if sender_pickup_point_snapshot is not None:
            existing.sender_pickup_point_snapshot = sender_pickup_point_snapshot
        await db.commit()
    result = await OzonDeliveryClient().create_order(payload, str(key))
    postings = result.get("postings") or []
    first = postings[0] if postings else {}
    order_number = result.get("order_number")
    posting_number = first.get("posting_number")
    if not order_number and not posting_number:
        existing.recipient_snapshot = {**(existing.recipient_snapshot or {}), "ozon_create_response": result}
        await db.commit()
        raise HTTPException(status_code=502, detail="Ozon не вернул номер заказа или отправления; ответ сохранён")
    existing.provider_shipment_id = str(order_number or posting_number)
    existing.tracking_number = str(posting_number) if posting_number else None
    existing.recipient_snapshot = {**(existing.recipient_snapshot or {}), "ozon_create_response": result,
                                   "ozon_posting_numbers": [x.get("posting_number") for x in postings if x.get("posting_number")]}
    await db.commit()
    return {"shipment_id": str(existing.id), "provider": "ozon",
            "provider_order_number": existing.provider_shipment_id,
            "tracking_number": existing.tracking_number, "provider_data": result, "reused": False}


@router.post("/shipments/{shipment_id}/ozon/approve", dependencies=[Depends(require_permission("orders.fulfill"))])
async def approve_ozon_posting(shipment_id: str, payload: dict = Body(...), db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    if await db.scalar(select(Shipment.id).where(Shipment.id == sid, Shipment.provider == "ozon")) is None:
        raise HTTPException(status_code=404, detail="Отправление Ozon не найдено")
    return await OzonDeliveryClient().approve_posting(payload)


@router.post("/shipments/{shipment_id}/ozon/label", dependencies=[Depends(require_permission("orders.fulfill"))])
async def ozon_posting_label(shipment_id: str, payload: dict = Body(...), db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    if await db.scalar(select(Shipment.id).where(Shipment.id == sid, Shipment.provider == "ozon")) is None:
        raise HTTPException(status_code=404, detail="Отправление Ozon не найдено")
    return await OzonDeliveryClient().posting_label(payload)


@router.post("/shipments/{shipment_id}/ozon/refresh", dependencies=[Depends(require_permission("orders.fulfill"))])
async def refresh_ozon_shipment(shipment_id: str, payload: dict = Body(...), db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    shipment = await db.scalar(select(Shipment).where(Shipment.id == sid, Shipment.provider == "ozon").with_for_update())
    if not shipment:
        raise HTTPException(status_code=404, detail="Отправление Ozon не найдено")
    posting_numbers = payload.get("posting_numbers") or (shipment.recipient_snapshot or {}).get("ozon_posting_numbers") or []
    if not posting_numbers:
        raise HTTPException(status_code=422, detail="Не переданы posting_numbers")
    result = await OzonDeliveryClient().posting_info({"posting_numbers": posting_numbers})
    posting = (result.get("postings") or [{}])[0]
    raw = str(posting.get("status") or "unknown")
    normalized = carrier_status_to_internal("ozon", raw)
    changed = await _store_carrier_event(db, shipment, "ozon", raw, normalized, result,
        event_time=None, event_id=f"ozon:{posting.get('posting_number')}:{posting.get('status_changed_at')}")
    shipment.recipient_snapshot = {**(shipment.recipient_snapshot or {}), "ozon_last_status_response": result}
    await db.commit()
    return {"shipment_id": str(shipment.id), "provider_status": raw,
            "normalized_status": shipment.status.value, "event_added": changed, "provider_data": result}


@router.post("/shipments/{shipment_id}/ozon/cancel", dependencies=[Depends(require_permission("orders.fulfill"))])
async def cancel_ozon_posting(shipment_id: str, payload: dict = Body(...), db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    if await db.scalar(select(Shipment.id).where(Shipment.id == sid, Shipment.provider == "ozon")) is None:
        raise HTTPException(status_code=404, detail="Отправление Ozon не найдено")
    return await OzonDeliveryClient().cancel_posting(payload)


@router.post("/delivery/5post/warehouses", dependencies=[Depends(require_permission("orders.fulfill"))])
async def fivepost_create_warehouse(payload: list[dict] = Body(...)):
    return await FivePostClient().create_warehouse(payload)


@router.get("/delivery/5post/warehouses", dependencies=[Depends(require_permission("orders.fulfill"))])
async def fivepost_list_warehouses():
    return await FivePostClient().get_all_warehouses()


@router.get("/delivery/5post/warehouses/{warehouse_id}", dependencies=[Depends(require_permission("orders.fulfill"))])
async def fivepost_get_warehouse(warehouse_id: str):
    return await FivePostClient().get_warehouse(warehouse_id)


@router.get("/delivery/5post/pickup-points", dependencies=[Depends(require_permission("orders.fulfill"))])
async def fivepost_pickup_points(page_number: int = 0, page_size: int = 1000):
    if page_size < 1 or page_size > 1000:
        raise HTTPException(status_code=422, detail="page_size должен быть от 1 до 1000")
    if page_number < 0:
        raise HTTPException(status_code=422, detail="page_number не может быть отрицательным")
    return await FivePostClient().pickup_points(page_number, page_size)


@router.post("/orders/{order_id}/shipments/5post", dependencies=[Depends(require_permission("orders.fulfill"))])
async def create_fivepost_shipment(order_id: str, payload: dict = Body(...), db: AsyncSession = Depends(get_db)):
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == oid).with_for_update())
    if not order:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _assert_order_can_ship(order)
    sender_pickup_point_snapshot = payload.pop("sender_pickup_point_snapshot", None)
    partner_orders = payload.get("partnerOrders")
    if not isinstance(partner_orders, list) or not partner_orders:
        raise HTTPException(status_code=422, detail="Для 5Post требуется partnerOrders: непустой массив")
    if len(partner_orders) != 1:
        raise HTTPException(status_code=422, detail="В этой версии поддерживается одно отправление 5Post на заказ")
    partner_order = partner_orders[0]
    sender_order_id = str(partner_order.get("senderOrderId") or order.order_number)
    partner_order["senderOrderId"] = sender_order_id
    existing = await db.scalar(select(Shipment).where(
        Shipment.order_id == order.id, Shipment.provider == "5post"
    ).with_for_update())
    if existing and existing.provider_shipment_id:
        return {"shipment_id": str(existing.id), "provider_order_id": existing.provider_shipment_id,
                "sender_order_id": sender_order_id, "reused": True}
    had_prior_attempt = existing is not None
    if existing is None:
        existing = Shipment(order_id=order.id, provider="5post", status=ShipmentStatus.CREATED,
            recipient_snapshot={"fivepost_create_request": payload, "fivepost_sender_order_id": sender_order_id},
            sender_pickup_point_snapshot=sender_pickup_point_snapshot)
        db.add(existing)
        await db.commit()
        await db.refresh(existing)
    else:
        saved = existing.recipient_snapshot or {}
        payload = saved.get("fivepost_create_request", payload)
        sender_order_id = saved.get("fivepost_sender_order_id", sender_order_id)
        if sender_pickup_point_snapshot is not None:
            existing.sender_pickup_point_snapshot = sender_pickup_point_snapshot
        await db.commit()
    client = FivePostClient()
    result = None
    if had_prior_attempt:
        # Recover an earlier ambiguous attempt by senderOrderId before resubmitting.
        try:
            previous = await client.order_status([{"senderOrderId": sender_order_id}])
            previous_rows = previous if isinstance(previous, list) else previous.get("content", [])
            if previous_rows and previous_rows[0].get("orderId"):
                result = previous_rows
        except HTTPException:
            # No provider record or status lookup unavailable; the saved senderOrderId is reused.
            result = None
    if result is None:
        result = await client.create_orders(payload)
    # API responses can include the UUID in several envelope variants; retain full response regardless.
    def find_order_id(obj):
        if isinstance(obj, dict):
            for key in ("orderId", "id"):
                if obj.get(key):
                    return obj[key]
            for value in obj.values():
                found = find_order_id(value)
                if found:
                    return found
        elif isinstance(obj, list):
            for value in obj:
                found = find_order_id(value)
                if found:
                    return found
        return None
    provider_id = find_order_id(result)
    existing.provider_shipment_id = str(provider_id) if provider_id else None
    existing.tracking_number = str(partner_order.get("trackingNumber")) if partner_order.get("trackingNumber") else None
    existing.recipient_snapshot = {**(existing.recipient_snapshot or {}), "fivepost_create_response": result}
    await db.commit()
    return {"shipment_id": str(existing.id), "provider": "5post",
            "provider_order_id": existing.provider_shipment_id, "sender_order_id": sender_order_id,
            "provider_data": result,
            "note": None if provider_id else "Ответ сохранён; проверьте идентификатор заказа в ответе 5Post."}


@router.post("/shipments/{shipment_id}/5post/refresh", dependencies=[Depends(require_permission("orders.fulfill"))])
async def refresh_fivepost_shipment(shipment_id: str, db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    shipment = await db.scalar(select(Shipment).where(Shipment.id == sid, Shipment.provider == "5post").with_for_update())
    if not shipment:
        raise HTTPException(status_code=404, detail="Отправление 5Post не найдено")
    snap = shipment.recipient_snapshot or {}
    request_row = {"senderOrderId": snap.get("fivepost_sender_order_id")}
    if shipment.provider_shipment_id:
        request_row["orderId"] = shipment.provider_shipment_id
    result = await FivePostClient().order_status([request_row])
    rows = result if isinstance(result, list) else result.get("content", [])
    row = rows[0] if rows else {}
    raw = str(row.get("status") or "UNKNOWN")
    execution = str(row.get("executionStatus") or "")
    normalized = carrier_status_to_internal("5post", raw, execution)
    event_time = None
    try:
        if row.get("changeDate"):
            event_time = datetime.fromisoformat(row["changeDate"].replace("Z", "+00:00"))
    except ValueError:
        pass
    event_id = f"5post:{row.get('orderId') or request_row['senderOrderId']}:{row.get('changeDate')}:{raw}:{execution}"
    changed = await _store_carrier_event(db, shipment, "5post", f"{raw}/{execution}", normalized,
        result if isinstance(result, dict) else {"response": result}, event_time, event_id)
    shipment.recipient_snapshot = {**snap, "fivepost_last_status_response": result}
    await db.commit()
    return {"shipment_id": str(shipment.id), "provider_status": raw, "execution_status": execution,
            "normalized_status": shipment.status.value, "event_added": changed, "provider_data": result}


@router.post("/shipments/{shipment_id}/5post/label", dependencies=[Depends(require_permission("orders.fulfill"))])
async def fivepost_label(shipment_id: str, body: dict = Body(...)):
    sender_order_ids = body.get("sender_order_ids") or []
    if not sender_order_ids:
        raise HTTPException(status_code=422, detail="Нужен sender_order_ids")
    fmt = str(body.get("format") or "PDF").upper()
    if fmt not in {"PDF", "ZIP"}:
        raise HTTPException(status_code=422, detail="format должен быть PDF или ZIP")
    return await FivePostClient().labels_by_sender_id(sender_order_ids, fmt)


@router.delete("/shipments/{shipment_id}/5post/cancel", dependencies=[Depends(require_permission("orders.fulfill"))])
async def cancel_fivepost_shipment(shipment_id: str, db: AsyncSession = Depends(get_db)):
    try:
        sid = uuid.UUID(shipment_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор отправления")
    shipment = await db.scalar(select(Shipment).where(Shipment.id == sid, Shipment.provider == "5post").with_for_update())
    if not shipment:
        raise HTTPException(status_code=404, detail="Отправление 5Post не найдено")
    sender_id = (shipment.recipient_snapshot or {}).get("fivepost_sender_order_id")
    if not sender_id:
        raise HTTPException(status_code=409, detail="Не сохранён senderOrderId")
    return await FivePostClient().cancel_by_sender_id(sender_id)


public_router = APIRouter(prefix="/shipping", tags=["carrier-webhooks"])

# Provider pickup points are cached server-side. 5Post explicitly limits full
# point-list downloads, so the website must never trigger a full download per map pan.
_PICKUP_CACHE: dict[str, tuple[float, list[dict]]] = {}
_PICKUP_CACHE_LOCKS: dict[str, asyncio.Lock] = {"ozon": asyncio.Lock(), "fivepost": asyncio.Lock(), "cdek": asyncio.Lock()}
_PICKUP_CACHE_TTL_SECONDS = 12 * 60 * 60
_OZON_CACHE_BUILD_TASK: asyncio.Task | None = None
_OZON_CACHE_BUILD_ERROR: str | None = None


def _ozon_disk_cache_fresh() -> bool:
    cache_dir = Path(settings.media_storage_path).resolve()
    cache_path = cache_dir / "pickup-points-ozon.sqlite3"
    meta_path = cache_dir / "pickup-points-ozon.meta.json"
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        saved_at = float(meta.get("saved_at", 0))
        return cache_path.is_file() and cache_path.stat().st_size > 0 and time.time() - saved_at < _PICKUP_CACHE_TTL_SECONDS
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        return False


async def _warm_ozon_cache_background() -> None:
    global _OZON_CACHE_BUILD_ERROR
    try:
        # Use an intentionally empty viewport so the cache build never constructs
        # a nationwide list in RAM after writing the disk cache.
        await _get_cached_ozon_visible_points({"north": -89.999, "south": -90.0, "east": -179.999, "west": -180.0})
        _OZON_CACHE_BUILD_ERROR = None
    except Exception as exc:
        _OZON_CACHE_BUILD_ERROR = str(getattr(exc, "detail", None) or exc)[:800]
        # The map endpoint returns a compact 502 to the browser; preserve the
        # complete server-side traceback so the exact failing Ozon stage is visible.
        import logging
        logging.getLogger(__name__).exception(
            "OZON_PVZ_CACHE_BUILD_FAILED error_type=%s detail=%s",
            type(exc).__name__, _OZON_CACHE_BUILD_ERROR,
        )


def _normalize_ozon_delivery_point(row: dict) -> dict | None:
    raw_id = row.get("delivery_point_id")
    try:
        point_id = int(raw_id)
    except (TypeError, ValueError):
        return None
    coordinates = row.get("coordinates") or {}
    if not isinstance(coordinates, dict):
        return None
    lat = coordinates.get("latitude", coordinates.get("lat"))
    lng = coordinates.get("longitude", coordinates.get("lng", coordinates.get("long")))
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180):
        return None
    schedule = row.get("schedule") or []
    if not isinstance(schedule, list):
        schedule = []
    return {
        "provider": "ozon",
        "code": str(point_id),
        "id": str(point_id),
        "name": str(row.get("name") or "Пункт выдачи Ozon"),
        "address": str(row.get("full_address") or ""),
        "lat": lat,
        "lng": lng,
        "type": str(row.get("type") or "pvz"),
        "hours": schedule,
        "is_cluster": False,
    }


def _ozon_missing_delivery_point_ids(error: Exception) -> set[int]:
    """Read missing PVZ IDs from the documented Ozon 404 message."""
    detail = str(getattr(error, "detail", None) or error)
    marker = "Не найдены пункты выдачи:"
    position = detail.find(marker)
    if position < 0:
        return set()
    tail = detail[position + len(marker):]
    # Stop at the end of the message fragment; only numeric IDs are accepted.
    tail = tail.split('"}', 1)[0]
    return {int(value) for value in re.findall(r"\d+", tail)}


async def _ozon_delivery_point_info_batch(client: OzonDeliveryClient, point_ids: list[int]) -> list[dict]:
    """Load point details like the working bot and recover batches with stale IDs.

    Ozon can return 404 for a whole /delivery-point/info batch if it contains
    deleted/obsolete IDs. Retry once after removing IDs named in the response.
    """
    working_ids = list(dict.fromkeys(int(value) for value in point_ids if int(value) > 0))
    recovered_missing = False

    while working_ids:
        try:
            response = await client.delivery_point_info({"delivery_point_ids": working_ids})
        except HTTPException as exc:
            detail = str(exc.detail or exc)
            if exc.status_code == 502 and "404" in detail and not recovered_missing:
                missing = _ozon_missing_delivery_point_ids(exc) & set(working_ids)
                if missing:
                    working_ids = [value for value in working_ids if value not in missing]
                    recovered_missing = True
                    continue
            raise

        envelope = response.get("result") if isinstance(response, dict) and isinstance(response.get("result"), dict) else response
        rows = envelope.get("delivery_points") if isinstance(envelope, dict) else None
        if not isinstance(rows, list):
            raise HTTPException(
                status_code=502,
                detail="Ozon Delivery API: ответ /v1/delivery-point/info не содержит delivery_points",
            )
        return [row for row in rows if isinstance(row, dict)]

    return []


def _read_ozon_points_from_db(path: Path, bounds: dict[str, float]) -> list[dict]:
    """Read visible points from a completed or currently-building SQLite cache."""
    if not path.is_file() or path.stat().st_size == 0:
        return []
    visible: list[dict] = []
    try:
        connection = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True, timeout=2)
        try:
            cursor = connection.execute(
                "SELECT payload FROM points WHERE lat BETWEEN ? AND ? AND lng BETWEEN ? AND ?",
                (bounds["south"], bounds["north"], bounds["west"], bounds["east"]),
            )
            for (payload,) in cursor:
                try:
                    visible.append(json.loads(payload))
                except (ValueError, TypeError):
                    continue
        finally:
            connection.close()
    except sqlite3.OperationalError:
        # The background builder may not have created the table or committed a page yet.
        return []
    return visible


async def _get_cached_ozon_visible_points(bounds: dict[str, float]) -> list[dict]:
    """Read Ozon Delivery PVZ from an indexed SQLite cache, filtered by viewport.

    The supplied Ozon Delivery API manual exposes a paginated list and info
    endpoint, not a map/viewport endpoint. Build the local catalog page-by-page
    and keep only one batch (<=100 IDs/details) in RAM. SQLite indexes make
    viewport reads fast without deserializing the nationwide catalog.
    """
    cache_dir = Path(settings.media_storage_path).resolve()
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / "pickup-points-ozon.sqlite3"
    meta_path = cache_dir / "pickup-points-ozon.meta.json"
    now = time.time()

    def read_visible(path: Path) -> list[dict]:
        return _read_ozon_points_from_db(path, bounds)

    def cache_is_fresh() -> bool:
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            saved_at = float(meta.get("saved_at", 0))
            return cache_path.is_file() and cache_path.stat().st_size > 0 and now - saved_at < _PICKUP_CACHE_TTL_SECONDS
        except (OSError, ValueError, TypeError, json.JSONDecodeError):
            return False

    if cache_is_fresh():
        return read_visible(cache_path)

    lock = _PICKUP_CACHE_LOCKS.setdefault("ozon", asyncio.Lock())
    async with lock:
        now = time.time()
        if cache_is_fresh():
            return read_visible(cache_path)

        client = OzonDeliveryClient()
        temp_path = cache_path.with_suffix(".sqlite3.tmp")
        temp_path.unlink(missing_ok=True)
        connection = sqlite3.connect(temp_path, timeout=30)
        cursor = connection.cursor()
        cursor.execute("CREATE TABLE points (point_id INTEGER PRIMARY KEY, lat REAL NOT NULL, lng REAL NOT NULL, payload TEXT NOT NULL)")
        cursor.execute("CREATE INDEX points_lat_lng_idx ON points (lat, lng)")
        next_cursor: str | None = None
        seen_cursors: set[str] = set()
        written = 0
        async def fetch_list_page(cursor_value: str | None):
            pagination: dict[str, Any] = {"limit": 100}
            if cursor_value:
                pagination["cursor"] = cursor_value
            return await client.list_delivery_points({"pagination": pagination})

        try:
            # Cursor pages must be requested in order, but the next list request
            # can run while /delivery-point/info resolves the current page.
            # This overlaps network latency without increasing concurrent Ozon
            # requests beyond two or changing the API page size/rate profile.
            pending_list_page: asyncio.Task | None = asyncio.create_task(fetch_list_page(None))
            for _page in range(10000):
                if pending_list_page is None:
                    raise HTTPException(status_code=502, detail="Ozon Delivery API: отсутствует следующая страница списка ПВЗ")
                current_task = pending_list_page
                pending_list_page = None
                response = await current_task
                envelope = response.get("result") if isinstance(response, dict) and isinstance(response.get("result"), dict) else response
                rows = envelope.get("delivery_points") if isinstance(envelope, dict) else None
                if not isinstance(rows, list):
                    raise HTTPException(status_code=502, detail="Ozon Delivery API: ответ /v1/delivery-point/list не содержит delivery_points")
                ids: list[int] = []
                page_seen: set[int] = set()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    try:
                        point_id = int(row.get("delivery_point_id"))
                    except (TypeError, ValueError):
                        continue
                    if point_id > 0 and point_id not in page_seen:
                        page_seen.add(point_id)
                        ids.append(point_id)
                raw_next = envelope.get("next_cursor")
                if raw_next:
                    raw_next = str(raw_next)
                    if raw_next in seen_cursors or raw_next == next_cursor:
                        raise HTTPException(status_code=502, detail="Ozon Delivery API: повторился pagination.next_cursor")
                    seen_cursors.add(raw_next)
                    next_cursor = raw_next
                    pending_list_page = asyncio.create_task(fetch_list_page(next_cursor))

                if ids:
                    details = await _ozon_delivery_point_info_batch(client, ids)
                    batch: list[tuple[int, float, float, str]] = []
                    for row in details:
                        if not isinstance(row, dict):
                            continue
                        point = _normalize_ozon_delivery_point(row)
                        if point is None:
                            continue
                        batch.append((int(point["id"]), float(point["lat"]), float(point["lng"]), json.dumps(point, ensure_ascii=False, separators=(",", ":"))))
                    if batch:
                        cursor.executemany("INSERT OR REPLACE INTO points (point_id, lat, lng, payload) VALUES (?, ?, ?, ?)", batch)
                        connection.commit()
                        written += len(batch)
                if not pending_list_page:
                    break
            else:
                if pending_list_page is not None:
                    pending_list_page.cancel()
                raise HTTPException(status_code=502, detail="Ozon Delivery API: превышен лимит страниц списка ПВЗ")
            if written == 0:
                raise HTTPException(status_code=502, detail="Ozon Delivery API: список ПВЗ пуст или не содержит координат")
            connection.execute("PRAGMA optimize")
            connection.close()
            temp_path.replace(cache_path)
            meta_tmp = meta_path.with_suffix(".json.tmp")
            meta_tmp.write_text(json.dumps({"saved_at": time.time(), "count": written}, ensure_ascii=False), encoding="utf-8")
            meta_tmp.replace(meta_path)
        except Exception:
            if pending_list_page is not None and not pending_list_page.done():
                pending_list_page.cancel()
            try:
                connection.close()
            except Exception:
                pass
            temp_path.unlink(missing_ok=True)
            raise

    return read_visible(cache_path)


def _normalize_fivepost_point(row: dict) -> dict | None:
    address = row.get("address") or {}
    lat = address.get("lat")
    lng = address.get("lng")
    code = row.get("id") or row.get("mdmCode")
    if lat is None or lng is None or code is None:
        return None
    return {
        "provider": "fivepost", "code": str(code),
        "id": str(row.get("id") or code),
        "mdm_code": str(row.get("mdmCode") or ""),
        "name": str(row.get("name") or row.get("partnerName") or "Пункт выдачи 5Post"),
        "address": str(row.get("fullAddress") or row.get("shortAddress") or ""),
        "lat": float(lat), "lng": float(lng),
        "type": str(row.get("type") or "ISSUE_POINT"),
        "hours": row.get("workHours") or [],
        "additional": str(row.get("additional") or ""),
    }


def _normalize_cdek_point(row: dict) -> dict | None:
    location = row.get("location") or {}
    if not isinstance(location, dict):
        location = {}
    lat = location.get("latitude", row.get("latitude", row.get("lat")))
    lng = location.get("longitude", row.get("longitude", row.get("lng", row.get("lon"))))
    code = row.get("code") or row.get("id")
    if lat is None or lng is None or not code:
        return None
    address = (location.get("address") or location.get("address_full")
               or row.get("address") or row.get("full_address") or "")
    city = location.get("city") or row.get("city") or ""
    if isinstance(address, dict):
        address = ", ".join(str(address.get(k) or "") for k in
                            ("region", "city", "street", "house") if address.get(k))
    return {
        "provider": "cdek", "code": str(code), "id": str(code),
        "name": str(row.get("name") or row.get("office_name") or "Пункт выдачи СДЭК"),
        "address": ", ".join(x for x in (str(city), str(address)) if x),
        "lat": float(lat), "lng": float(lng),
        "type": str(row.get("type") or "PVZ"),
        "hours": row.get("work_time") or row.get("work_time_list") or [],
    }


async def _resolve_cdek_region_code(latitude: float, longitude: float) -> int:
    """Resolve map coordinates to a CDEK region, with no city selection in the UI."""
    client = CDEKClient()
    response = await client.request(
        "GET", "/location/coordinates",
        params={"latitude": latitude, "longitude": longitude, "lang": "rus"},
    )
    candidate = response[0] if isinstance(response, list) and response else response
    if not isinstance(candidate, dict):
        candidate = {}
    if isinstance(candidate.get("city"), dict):
        candidate = candidate["city"]
    region_code = candidate.get("region_code") or candidate.get("regionCode")
    if region_code is not None:
        try:
            return int(region_code)
        except (TypeError, ValueError):
            pass
    city_name = str(candidate.get("city") or candidate.get("name") or "").strip()
    if not city_name:
        raise HTTPException(status_code=404, detail="СДЭК не определил область в центре карты")
    cities_response = await client.request(
        "GET", "/location/cities",
        params={"city": city_name, "country_codes": "RU", "size": 100, "lang": "rus"},
    )
    cities = cities_response if isinstance(cities_response, list) else (
        cities_response.get("items") or cities_response.get("cities") or [])
    normalized = city_name.casefold().replace("ё", "е")
    matches = [item for item in cities if isinstance(item, dict)
               and str(item.get("city") or item.get("name") or "").casefold().replace("ё", "е") == normalized]
    for item in matches or cities:
        code = item.get("region_code") or item.get("regionCode")
        if code is not None:
            try:
                return int(code)
            except (TypeError, ValueError):
                continue
    raise HTTPException(status_code=404, detail="СДЭК не смог определить регион для области карты")


async def _load_cdek_pickup_points(region_code: int) -> list[dict]:
    """Load CDEK PVZ in the map region; the API result is filtered to viewport afterwards."""
    client = CDEKClient()
    result: list[dict] = []
    seen_codes: set[str] = set()
    for page in range(100):
        response = await client.request(
            "GET", "/deliverypoints",
            params={"region_code": region_code, "type": "PVZ", "country_code": "RU",
                    "size": 1000, "page": page, "lang": "rus"},
        )
        rows = response if isinstance(response, list) else (
            response.get("items") or response.get("delivery_points") or response.get("points") or [])
        if not isinstance(rows, list) or not rows:
            break
        added = 0
        for row in rows:
            point = _normalize_cdek_point(row) if isinstance(row, dict) else None
            if point and point["code"] not in seen_codes:
                seen_codes.add(point["code"])
                result.append(point)
                added += 1
        if added == 0 or len(rows) < 1000:
            break
    if not result:
        raise HTTPException(status_code=502, detail="СДЭК не вернул ПВЗ для региона, где находится карта")
    return result


async def _load_fivepost_pickup_points() -> list[dict]:
    client = FivePostClient()
    first = await client.pickup_points(0, 1000)
    if not isinstance(first, dict):
        raise HTTPException(status_code=502, detail="Некорректный ответ API 5Post: ожидался JSON-объект")
    if first.get("success") is False:
        raise HTTPException(status_code=502, detail=f"5Post: {first.get('errorMsg') or 'ошибка получения ПВЗ'}")
    first_rows = first.get("content") or []
    result = [point for row in first_rows if (point := _normalize_fivepost_point(row))]
    try:
        total_pages = max(1, int(first.get("totalPages", 1)))
    except (TypeError, ValueError):
        total_pages = 1
    # 1000 points/page; 3 concurrent pages stays within the documented 3000 points/sec cap.
    for start in range(1, min(total_pages, 1000), 3):
        page_numbers = range(start, min(start + 3, total_pages, 1000))
        responses = await asyncio.gather(*(client.pickup_points(page, 1000) for page in page_numbers))
        for response in responses:
            if not isinstance(response, dict) or response.get("success") is False:
                raise HTTPException(status_code=502, detail="5Post вернул ошибку при загрузке страниц ПВЗ")
            result.extend(point for row in (response.get("content") or []) if (point := _normalize_fivepost_point(row)))
    return result


async def _get_cached_pickup_points(provider: str, region_code: int | None = None) -> list[dict]:
    cache_key = f"{provider}:region:{region_code}" if provider == "cdek" else provider
    cache_hash = hashlib.sha256(cache_key.encode("utf-8")).hexdigest()[:16]
    cache_path = Path(settings.media_storage_path).resolve() / f"pickup-points-{provider}-{cache_hash}.json"
    now = time.time()
    cached = _PICKUP_CACHE.get(cache_key)
    if cached and now - cached[0] < _PICKUP_CACHE_TTL_SECONDS:
        return cached[1]
    lock = _PICKUP_CACHE_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        now = time.time()
        cached = _PICKUP_CACHE.get(cache_key)
        if cached and now - cached[0] < _PICKUP_CACHE_TTL_SECONDS:
            return cached[1]
        try:
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            saved_at = float(saved.get("saved_at", 0))
            saved_points = saved.get("items")
            if isinstance(saved_points, list) and saved_points and now - saved_at < _PICKUP_CACHE_TTL_SECONDS:
                _PICKUP_CACHE[cache_key] = (saved_at, saved_points)
                return saved_points
        except (OSError, ValueError, TypeError):
            pass
        if provider == "fivepost":
            points = await _load_fivepost_pickup_points()
        elif provider == "ozon":
            raise HTTPException(status_code=500, detail="Для Ozon используйте indexed disk cache handler")
        else:
            if region_code is None:
                raise HTTPException(status_code=422, detail="Для СДЭК не переданы координаты центра карты")
            points = await _load_cdek_pickup_points(region_code)
        saved_at = time.time()
        _PICKUP_CACHE[cache_key] = (saved_at, points)
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache_path.with_suffix(".tmp")
            temporary.write_text(json.dumps({"saved_at": saved_at, "items": points}, ensure_ascii=False), encoding="utf-8")
            temporary.replace(cache_path)
        except OSError:
            pass
        return points


@public_router.get("/pickup-points")
async def storefront_pickup_points(
    north: float = Query(..., ge=-90, le=90),
    east: float = Query(..., ge=-180, le=180),
    south: float = Query(..., ge=-90, le=90),
    west: float = Query(..., ge=-180, le=180),
    zoom: float = Query(11, ge=0, le=19),
    services: str = Query("ozon", max_length=40),
    center_lat: float | None = Query(None, ge=-90, le=90),
    center_lng: float | None = Query(None, ge=-180, le=180),
):
    """Return pickup points in the viewport; CDEK locality is resolved invisibly from map coordinates."""
    if north <= south:
        raise HTTPException(status_code=422, detail="Некорректные границы карты")
    if services == "fivepost" and (north - south > 8 or east - west > 12):
        raise HTTPException(status_code=422, detail="Область карты слишком большая для 5Post; приблизьте карту")
    if services not in {"ozon", "fivepost", "cdek"}:
        raise HTTPException(status_code=422, detail="Для карты поддерживаются службы ozon, fivepost и cdek")
    region_code = None
    if services == "cdek":
        latitude = center_lat if center_lat is not None else (north + south) / 2
        longitude = center_lng if center_lng is not None else (east + west) / 2
        region_code = await _resolve_cdek_region_code(latitude, longitude)
    bounds = {"north": north, "east": east, "south": south, "west": west}
    if services == "ozon":
        # Build the nationwide Ozon catalog in the background. Return already
        # committed viewport rows from the temporary SQLite cache while warming.
        global _OZON_CACHE_BUILD_TASK, _OZON_CACHE_BUILD_ERROR
        if not _ozon_disk_cache_fresh():
            if _OZON_CACHE_BUILD_TASK is not None and _OZON_CACHE_BUILD_TASK.done():
                task_error = _OZON_CACHE_BUILD_TASK.exception()
                if task_error:
                    _OZON_CACHE_BUILD_ERROR = str(task_error)[:800]
                _OZON_CACHE_BUILD_TASK = None
            if _OZON_CACHE_BUILD_ERROR:
                raise HTTPException(status_code=502, detail=f"Не удалось загрузить каталог ПВЗ Ozon: {_OZON_CACHE_BUILD_ERROR}")
            if _OZON_CACHE_BUILD_TASK is None:
                _OZON_CACHE_BUILD_TASK = asyncio.create_task(_warm_ozon_cache_background())
            cache_dir = Path(settings.media_storage_path).resolve()
            final_cache = cache_dir / "pickup-points-ozon.sqlite3"
            partial_cache = final_cache.with_suffix(".sqlite3.tmp")
            visible = _read_ozon_points_from_db(partial_cache, bounds)
            # If a stale full cache exists, keep serving it until refreshed points
            # for this viewport have appeared in the new cache.
            if not visible:
                visible = _read_ozon_points_from_db(final_cache, bounds)
            return {
                "provider": "ozon", "items": visible, "count": len(visible), "cached": bool(visible),
                "loading": True,
                "message": "Обновляем каталог ПВЗ Ozon. Уже загруженные пункты отображаются; карта обновится автоматически.",
            }
        visible = await _get_cached_ozon_visible_points(bounds)
    else:
        points = await _get_cached_pickup_points(services, region_code)
        visible = [p for p in points if south <= p["lat"] <= north and west <= p["lng"] <= east]
    return {"provider": services, "items": visible, "count": len(visible), "cached": True}


@public_router.post("/5post/callback")
async def fivepost_callback(
    request: Request,
    db: AsyncSession = Depends(get_db),
    authorization: str | None = Header(default=None),
    x_fivepost_token: str | None = Header(default=None),
):
    """5Post callback receiver. A shared secret must be configured before activation."""
    secret = settings.fivepost_callback_token
    if not secret:
        raise HTTPException(status_code=503, detail="5Post callback secret не настроен")
    supplied = x_fivepost_token or (authorization[7:] if authorization and authorization.lower().startswith("bearer ") else None)
    if not supplied or not __import__("hmac").compare_digest(supplied, secret):
        raise HTTPException(status_code=401, detail="Неверный токен callback 5Post")
    payload = await request.json()
    data = payload.get("data") or {}
    sender_id = str(data.get("senderOrderId") or "")
    order_id = str(data.get("orderId") or "")
    shipment = None
    if order_id:
        shipment = await db.scalar(select(Shipment).where(
            Shipment.provider == "5post", Shipment.provider_shipment_id == order_id
        ).with_for_update())
    if shipment is None and sender_id:
        # JSON lookup is portable for PostgreSQL JSON columns.
        rows = (await db.execute(select(Shipment).where(Shipment.provider == "5post"))).scalars().all()
        shipment = next((x for x in rows if (x.recipient_snapshot or {}).get("fivepost_sender_order_id") == sender_id), None)
    if shipment is None:
        # 5Post requires HTTP 200 for accepted callback delivery; unknown orders are acknowledged for manual reconciliation.
        return JSONResponse({"accepted": False, "reason": "shipment_not_found"}, status_code=200)
    raw = str(data.get("status") or data.get("cargoStatus") or payload.get("type") or "UNKNOWN")
    execution = str(data.get("executionStatus") or "")
    normalized = carrier_status_to_internal("5post", raw, execution)
    identity = f"5post-callback:{payload.get('type')}:{order_id or sender_id}:{data.get('changeDate') or data.get('cargoStatusChangeDate')}:{raw}:{execution}"
    event_id = hashlib.sha256(identity.encode()).hexdigest()
    event_time = None
    for key in ("changeDate", "cargoStatusChangeDate", "statusTime"):
        try:
            if data.get(key):
                event_time = datetime.fromisoformat(str(data[key]).replace("Z", "+00:00"))
                break
        except ValueError:
            continue
    await _store_carrier_event(db, shipment, "5post", raw, normalized, payload, event_time, event_id)
    shipment.recipient_snapshot = {**(shipment.recipient_snapshot or {}), "fivepost_last_callback": payload}
    await db.commit()
    return JSONResponse({"accepted": True}, status_code=200)

@router.post("/orders/{order_id}/shipments/dispatch-retry", dependencies=[Depends(require_permission("orders.fulfill"))])
async def retry_automatic_carrier_dispatch(order_id: str, db: AsyncSession = Depends(get_db)):
    """Retry automatic carrier registration using the data saved in the order."""
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")
    order = await db.scalar(select(Order).where(Order.id == oid).with_for_update())
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    _assert_order_can_ship(order)
    provider = str(order.delivery_provider or "").strip().lower()
    if provider == "fivepost":
        provider = "5post"
    if provider not in {"ozon", "cdek", "5post"}:
        raise HTTPException(status_code=409, detail="В заказе не определена поддерживаемая служба доставки")
    shipment = await db.scalar(select(Shipment).where(
        Shipment.order_id == order.id, Shipment.provider == provider
    ).with_for_update())
    if shipment is not None and shipment.provider_shipment_id and shipment.auto_dispatch_status == "succeeded":
        return {
            "status": "succeeded", "shipment_id": str(shipment.id),
            "provider_shipment_id": shipment.provider_shipment_id,
            "tracking_number": shipment.tracking_number, "reused": True,
        }
    shipment = await enqueue_paid_order_dispatch(db, order)
    if shipment is None:
        raise HTTPException(status_code=409, detail="Не удалось поставить отправление в очередь")
    previous_snapshot = shipment.recipient_snapshot or {}
    previous_error = str(shipment.auto_dispatch_error or "").lower()
    if provider == "ozon" and "cutoffat" in previous_error and ("в прошлом" in previous_error or "past" in previous_error):
        shipment.recipient_snapshot = {
            **previous_snapshot,
            "ozon_cutoff_refresh_required": True,
        }
        previous_snapshot = shipment.recipient_snapshot
    had_fivepost_request = provider == "5post" and bool(previous_snapshot.get("fivepost_create_request"))
    # Keep one prior attempt marker for 5Post: the dispatcher then queries by
    # senderOrderId before resubmitting an ambiguous create request.
    shipment.auto_dispatch_status = "pending"
    shipment.auto_dispatch_attempts = 1 if had_fivepost_request else 0
    shipment.auto_dispatch_error = None
    shipment.auto_dispatch_updated_at = datetime.now(timezone.utc)
    await db.commit()
    result = await dispatch_paid_order(db, order.id)
    refreshed = await db.scalar(select(Shipment).where(Shipment.id == shipment.id))
    return {
        "status": refreshed.auto_dispatch_status if refreshed else (result or {}).get("status"),
        "shipment_id": str(shipment.id),
        "provider_shipment_id": refreshed.provider_shipment_id if refreshed else None,
        "tracking_number": refreshed.tracking_number if refreshed else None,
        "error": refreshed.auto_dispatch_error if refreshed else (result or {}).get("error"),
    }


@router.post("/shipments/5post/supply", dependencies=[Depends(require_permission("orders.fulfill"))])
async def create_fivepost_dropoff_supply_endpoint(payload: dict = Body(...), db: AsyncSession = Depends(get_db)):
    """Create a dated 5Post drop-off supply from already registered 5Post orders."""
    shipment_ids = payload.get("shipment_ids")
    if not isinstance(shipment_ids, list) or not shipment_ids:
        raise HTTPException(status_code=422, detail="Передайте непустой массив shipment_ids")
    raw_date = payload.get("shipment_date")
    if not raw_date:
        raise HTTPException(status_code=422, detail="Укажите дату и время сдачи поставки 5Post")
    try:
        shipment_date = datetime.fromisoformat(str(raw_date).replace("Z", "+00:00"))
    except ValueError:
        raise HTTPException(status_code=422, detail="shipment_date должен быть ISO 8601 с часовым поясом")
    try:
        return await create_fivepost_dropoff_supply(db, [str(value) for value in shipment_ids], shipment_date)
    except CarrierConfigurationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except CarrierRequestError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

