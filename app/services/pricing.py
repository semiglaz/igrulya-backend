from decimal import Decimal, ROUND_HALF_UP

def calculate_discount_percent(old_price: Decimal | None, retail_price: Decimal) -> int | None:
    if old_price is None:
        return None
    if old_price <= 0 or old_price <= retail_price:
        return None
    return int(((old_price - retail_price) / old_price * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
