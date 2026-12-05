from app.models.entities import ShipmentStatus


def carrier_status_to_internal(provider: str, raw_status: str, execution_status: str | None = None):
    """Map only documented/known carrier states; unknown states are not guessed."""
    raw = (raw_status or "").lower()
    execution = (execution_status or "").lower()
    if provider == "ozon":
        if raw == "delivered":
            return ShipmentStatus.DELIVERED
        if raw in {"canceled", "cancelled"}:
            return ShipmentStatus.CANCELLED
        if raw == "ready_for_shipping":
            return ShipmentStatus.LABEL_CREATED
        if raw == "in_delivery_point":
            return ShipmentStatus.READY_FOR_PICKUP
        if raw in {"in_container", "acceptance_in_progress", "on_way",
                   "not_accepted_to_delivery", "in_courier_service"}:
            return ShipmentStatus.IN_TRANSIT
        if raw in {"created", "forming", "forming_failed"}:
            return ShipmentStatus.CREATED
    if provider == "5post":
        if raw == "done" and execution == "picked_up":
            return ShipmentStatus.DELIVERED
        if raw == "cancelled":
            return ShipmentStatus.CANCELLED
        if execution in {"picked_up", "ready_for_pickup"}:
            return ShipmentStatus.READY_FOR_PICKUP
        if execution in {"shipped", "in_transit", "sorted_in_warehouse",
                         "arrived_to_warehouse", "arrived_to_pickup_point"}:
            return ShipmentStatus.IN_TRANSIT
    return None
