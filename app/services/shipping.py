from fastapi import HTTPException
from app.models.entities import ShipmentStatus

ALLOWED_TRANSITIONS = {
    ShipmentStatus.CREATED: {ShipmentStatus.LABEL_CREATED, ShipmentStatus.CANCELLED},
    ShipmentStatus.LABEL_CREATED: {ShipmentStatus.HANDED_OVER, ShipmentStatus.CANCELLED},
    ShipmentStatus.HANDED_OVER: {ShipmentStatus.IN_TRANSIT, ShipmentStatus.READY_FOR_PICKUP, ShipmentStatus.DELIVERED},
    ShipmentStatus.IN_TRANSIT: {ShipmentStatus.READY_FOR_PICKUP, ShipmentStatus.DELIVERED},
    ShipmentStatus.READY_FOR_PICKUP: {ShipmentStatus.DELIVERED, ShipmentStatus.CANCELLED},
    ShipmentStatus.DELIVERED: set(),
    ShipmentStatus.CANCELLED: set(),
}


def validate_shipment_transition(current: ShipmentStatus, target: ShipmentStatus) -> None:
    if current == target:
        return
    if target not in ALLOWED_TRANSITIONS.get(current, set()):
        raise HTTPException(
            status_code=409,
            detail=f"Недопустимый переход статуса отправления: {current.value} -> {target.value}",
        )


def normalize_provider(provider: str) -> str:
    normalized = provider.strip().lower()
    if normalized == "fivepost":
        normalized = "5post"
    if normalized not in {"cdek", "ozon", "5post"}:
        raise HTTPException(status_code=422, detail="Неподдерживаемая служба доставки")
    return normalized
