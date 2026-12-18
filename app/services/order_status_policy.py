from app.models.entities import OrderStatus

# Manual CRM transitions. Payment state is controlled by YooKassa; order logistics
# are controlled by staff as the package moves to the pickup point.
ALLOWED_ADMIN_TRANSITIONS = {
    OrderStatus.NEW: {OrderStatus.AWAITING_PAYMENT, OrderStatus.CANCELLED},
    OrderStatus.AWAITING_PAYMENT: {OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK},
    OrderStatus.PAID: {OrderStatus.PROCESSING, OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK},
    OrderStatus.PROCESSING: {OrderStatus.PACKED, OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK},
    OrderStatus.PACKED: {OrderStatus.IN_TRANSIT, OrderStatus.CANCELLED, OrderStatus.WAITING_RESTOCK},
    OrderStatus.IN_TRANSIT: {OrderStatus.READY_FOR_PICKUP, OrderStatus.CANCELLED},
    OrderStatus.READY_FOR_PICKUP: {OrderStatus.COMPLETED, OrderStatus.CANCELLED},
    # Legacy statuses remain manageable for orders created before the migration.
    OrderStatus.READY_TO_SHIP: {OrderStatus.PACKED, OrderStatus.IN_TRANSIT, OrderStatus.WAITING_RESTOCK, OrderStatus.CANCELLED},
    OrderStatus.SHIPPED: {OrderStatus.READY_FOR_PICKUP, OrderStatus.COMPLETED, OrderStatus.CANCELLED},
    OrderStatus.COMPLETED: {OrderStatus.CANCELLED},
    OrderStatus.CANCELLED: set(),
    OrderStatus.WAITING_RESTOCK: {OrderStatus.PROCESSING, OrderStatus.CANCELLED},
}

AUTO_EXPIRY_CANCELLATION_COMMENT = (
    "Автоматическая отмена: истёк срок резерва неоплаченного заказа"
)


def is_manually_cancelled(order_status: OrderStatus, latest_history_comment: str | None) -> bool:
    """Distinguish a customer/staff cancellation from expiry-worker cancellation."""
    return (
        order_status == OrderStatus.CANCELLED
        and latest_history_comment != AUTO_EXPIRY_CANCELLATION_COMMENT
    )

def can_restore_late_reservation(*, stock_quantity: int, reserved_quantity: int, reservation_quantity: int, order_quantity: int, reservation_released: bool = False) -> bool:
    """Whether this order's own reservation can be reclaimed without stealing others' stock."""
    if min(stock_quantity, reserved_quantity, reservation_quantity, order_quantity) < 0:
        return False
    if reservation_quantity != order_quantity:
        return False
    own_reservation_in_balance = 0 if reservation_released else reservation_quantity
    return stock_quantity - reserved_quantity + own_reservation_in_balance >= order_quantity
