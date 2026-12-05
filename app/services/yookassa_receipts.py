"""Receipt payload builders for YooKassa's built-in 'Receipts from YooKassa' solution."""
from decimal import Decimal, ROUND_HALF_UP
from typing import Iterable

from app.core.config import settings
from app.models.entities import Order, OrderItem

CENT = Decimal("0.01")


def _money(value: Decimal) -> str:
    return str(Decimal(value).quantize(CENT, rounding=ROUND_HALF_UP))


def _discounted_unit_groups(order: Order, items: Iterable[OrderItem]):
    """Return receipt groups with unit prices after allocating order discount by item value.

    Discount is derived from the order's actual payable total and allocated in cents
    over individual units using largest remainder, so receipt line totals reconcile
    with grand_total and item quantities remain true.
    """
    rows = list(items)
    units = []
    base_total_cents = 0
    for index, item in enumerate(rows):
        unit_cents = int((Decimal(item.unit_price).quantize(CENT) * 100).to_integral_value())
        for unit_index in range(int(item.quantity)):
            units.append((index, unit_index, unit_cents))
            base_total_cents += unit_cents

    # Derive the discount from the persisted payable total, not only from
    # order.discount_total. Older orders may have a stale/missing discount field
    # while grand_total already contains the promo discount. The receipt must
    # always reconcile to the amount charged by YooKassa.
    delivery_cents = int((Decimal(order.delivery_total or 0).quantize(CENT) * 100).to_integral_value())
    payable_goods_cents = int((Decimal(order.grand_total).quantize(CENT) * 100).to_integral_value()) - delivery_cents
    if payable_goods_cents < 0:
        raise ValueError("Итог заказа меньше стоимости доставки")
    if payable_goods_cents > base_total_cents:
        raise ValueError("Итог заказа превышает сумму товарных позиций; проверьте состав заказа")
    discount_cents = base_total_cents - payable_goods_cents
    if discount_cents <= 0 or base_total_cents <= 0:
        groups = {}
        for index, _, cents in units:
            groups[(index, cents)] = groups.get((index, cents), 0) + 1
        return [(rows[index], cents, qty) for (index, cents), qty in groups.items()]

    raw = []
    floor_sum = 0
    for pos, (index, unit_index, unit_cents) in enumerate(units):
        numerator = discount_cents * unit_cents
        allocated_floor = numerator // base_total_cents
        remainder = numerator % base_total_cents
        raw.append([index, unit_cents, allocated_floor, remainder, pos])
        floor_sum += allocated_floor
    remaining = discount_cents - floor_sum
    # Deterministic largest-remainder distribution; no unit can receive more than its price.
    for row in sorted(raw, key=lambda x: (-x[3], x[4]))[:remaining]:
        row[2] += 1
    groups = {}
    for index, original_cents, unit_discount, _, _ in raw:
        final_cents = max(0, original_cents - unit_discount)
        groups[(index, final_cents)] = groups.get((index, final_cents), 0) + 1
    return [(rows[index], cents, qty) for (index, cents), qty in groups.items()]


def _build_discounted_items(order: Order, items: Iterable[OrderItem], *, closing: bool = False):
    receipt_items = []
    total = Decimal("0.00")
    for item, unit_cents, quantity in _discounted_unit_groups(order, items):
        unit_price = (Decimal(unit_cents) / Decimal("100")).quantize(CENT)
        line_total = (unit_price * quantity).quantize(CENT)
        total += line_total
        receipt_items.append({
            "description": item.product_name_snapshot[:128],
            "quantity": f"{quantity:.3f}",
            "amount": {"value": _money(unit_price), "currency": order.currency},
            "vat_code": settings.yookassa_receipt_vat_code,
            "payment_mode": "full_payment" if closing else settings.yookassa_receipt_payment_mode,
            "payment_subject": settings.yookassa_receipt_payment_subject,
            "measure": "piece",
        })
    return receipt_items, total


def build_payment_receipt(order: Order, items: Iterable[OrderItem], email: str) -> dict:
    """Build a 54-FZ receipt for a fully prepaid order, including allocated promo discount."""
    receipt_items, total = _build_discounted_items(order, items)
    delivery = Decimal(order.delivery_total or 0).quantize(CENT)
    if delivery > 0:
        total += delivery
        receipt_items.append({
            "description": "Доставка", "quantity": "1.000",
            "amount": {"value": _money(delivery), "currency": order.currency},
            "vat_code": settings.yookassa_receipt_vat_code,
            "payment_mode": settings.yookassa_receipt_payment_mode,
            "payment_subject": "service", "measure": "piece",
        })
    expected = Decimal(order.grand_total).quantize(CENT)
    if total != expected:
        raise ValueError(f"Сумма позиций чека ({total}) не совпадает с суммой заказа ({expected})")
    return {"customer": {"email": email}, "items": receipt_items, "internet": "true"}

def build_partial_refund_receipt(*, email: str, currency: str, selected_items: list[dict]) -> dict:
    """Build the receipt part for a partial refund from validated order-item snapshots."""
    return {
        "customer": {"email": email},
        "items": [
            {
                "description": row["description"][:128],
                "quantity": f"{int(row['quantity']):.3f}",
                "amount": {"value": _money(Decimal(row["unit_price"])), "currency": currency},
                "vat_code": settings.yookassa_receipt_vat_code,
                "payment_mode": settings.yookassa_receipt_payment_mode,
                "payment_subject": settings.yookassa_receipt_payment_subject,
                "measure": "piece",
            }
            for row in selected_items
        ],
        "internet": "true",
    }


def build_prepayment_offset_receipt(order: Order, items: Iterable[OrderItem], email: str, paid_amount: Decimal) -> dict:
    """Build the closing receipt using the same discounted line allocation as payment."""
    receipt_items, total = _build_discounted_items(order, items, closing=True)
    delivery = Decimal(order.delivery_total or 0).quantize(CENT)
    if delivery > 0:
        total += delivery
        receipt_items.append({
            "description": "Доставка", "quantity": "1.000",
            "amount": {"value": _money(delivery), "currency": order.currency},
            "vat_code": settings.yookassa_receipt_vat_code,
            "payment_mode": "full_payment", "payment_subject": "service", "measure": "piece",
        })
    expected = Decimal(order.grand_total).quantize(CENT)
    paid = Decimal(paid_amount).quantize(CENT)
    if total != expected or paid != expected:
        raise ValueError(f"Сумма закрывающего чека ({total}) или предоплаты ({paid}) не совпадает с суммой заказа ({expected})")
    return {
        "customer": {"email": email}, "type": "payment", "send": "true",
        "items": receipt_items, "internet": "true",
        "settlements": [{"type": "prepayment", "amount": {"value": _money(paid), "currency": order.currency}}],
    }

