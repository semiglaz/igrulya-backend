from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.entities import BonusTransaction, LoyaltyAccount, Order, OrderItem, OrderStatus, PaymentStatus, User, Payment, Refund

RATE = Decimal("5.00")
CENT = Decimal("0.01")


async def award_order_cashback(db: AsyncSession, order: Order) -> Decimal:
    """Начислить 5% один раз после фактического получения; возвраты учесть по товарам."""
    if order.status != OrderStatus.COMPLETED or order.payment_status not in {PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED}:
        return Decimal("0.00")
    key = f"order-cashback:{order.id}"
    if await db.scalar(select(BonusTransaction.id).where(BonusTransaction.idempotency_key == key)):
        return Decimal("0.00")
    await db.scalar(select(User.id).where(User.id == order.user_id).with_for_update())
    account = await db.scalar(select(LoyaltyAccount).where(LoyaltyAccount.user_id == order.user_id).with_for_update())
    if account is None:
        account = LoyaltyAccount(user_id=order.user_id, level_id=None, balance=Decimal("0.00"))
        db.add(account); await db.flush()
    base = max(Decimal("0.00"), Decimal(order.grand_total))
    amount = (base * RATE / Decimal("100")).quantize(CENT, rounding=ROUND_HALF_UP)
    if amount <= 0:
        return Decimal("0.00")
    account.balance = Decimal(account.balance) + amount
    db.add(BonusTransaction(account_id=account.id, transaction_type="cashback", amount=amount,
        idempotency_key=key, source_type="order", source_id=order.id))
    await db.flush()
    refunds = (await db.execute(select(Payment, Refund).join(Refund, Refund.payment_id == Payment.id)
        .where(Payment.order_id == order.id, Refund.status == "succeeded").order_by(Refund.created_at))).all()
    for payment, refund in refunds:
        await reverse_order_cashback(db, payment, refund)
    return amount


async def reverse_order_cashback(db: AsyncSession, payment: Payment, refund: Refund) -> Decimal:
    """Пересчитать кешбэк и вернуть списанные бонусы по фактически возвращённым товарам."""
    if refund.status != "succeeded":
        return Decimal("0.00")
    order = await db.get(Order, payment.order_id)
    if order is None:
        return Decimal("0.00")
    refund_key = f"order-cashback-reversal:{refund.id}"
    restore_key = f"order-bonus-restore:{refund.id}"
    if await db.scalar(select(BonusTransaction.id).where(BonusTransaction.idempotency_key == refund_key)):
        return Decimal("0.00")
    items = (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
    gross_total = sum((Decimal(i.line_total) for i in items), Decimal("0.00"))
    net_total = max(Decimal("0.00"), Decimal(order.subtotal) - Decimal(order.discount_total))
    # Рассчитываем накопительный состав всех успешных возвратов, иначе второй
    # частичный возврат мог бы перезаписать целевой процент первого.
    successful_refunds = (await db.execute(select(Refund).where(
        Refund.payment_id == payment.id, Refund.status == "succeeded"
    ))).scalars().all()
    by_id = {str(i.id): i for i in items}
    returned_quantities = {}
    returned_all = False
    for saved_refund in successful_refunds:
        saved_items = (saved_refund.request_payload or {}).get("items")
        if saved_items == "all":
            returned_all = True
            break
        if isinstance(saved_items, list):
            for entry in saved_items:
                item_id = str(entry.get("order_item_id"))
                returned_quantities[item_id] = returned_quantities.get(item_id, 0) + int(entry.get("quantity", 0))
    if returned_all:
        returned_gross = gross_total
    elif returned_quantities:
        returned_gross = Decimal("0.00")
        for item_id, qty in returned_quantities.items():
            row = by_id.get(item_id)
            if row:
                returned_gross += (Decimal(row.unit_price) * min(qty, row.quantity)).quantize(CENT)
    else:
        # Старые записи без состава возврата не позволяют достоверно определить товар.
        # Не подменяем товарный расчёт пропорцией суммы платежа.
        return Decimal("0.00")
    if gross_total <= 0 or net_total <= 0:
        return Decimal("0.00")
    returned_net = min(net_total, (returned_gross * net_total / gross_total).quantize(CENT, rounding=ROUND_HALF_UP))
    ratio = min(Decimal("1.00"), returned_net / net_total)
    await db.scalar(select(User.id).where(User.id == order.user_id).with_for_update())
    account = await db.scalar(select(LoyaltyAccount).where(LoyaltyAccount.user_id == order.user_id).with_for_update())
    if account is None:
        return Decimal("0.00")

    cashback = await db.scalar(select(BonusTransaction).where(BonusTransaction.idempotency_key == f"order-cashback:{order.id}"))
    reversed_before = await db.scalar(select(func.coalesce(func.sum(BonusTransaction.amount), 0)).where(
        BonusTransaction.account_id == account.id, BonusTransaction.transaction_type == "cashback_reversal",
        BonusTransaction.source_type == "order_refund", BonusTransaction.source_id == order.id))
    target = (Decimal(cashback.amount) * ratio).quantize(CENT, rounding=ROUND_HALF_UP) if cashback else Decimal("0.00")
    delta = max(Decimal("0.00"), target - abs(Decimal(str(reversed_before or 0))))
    if cashback is not None:
        if delta:
            account.balance = Decimal(account.balance) - delta
        db.add(BonusTransaction(account_id=account.id, transaction_type="cashback_reversal", amount=-delta,
            idempotency_key=refund_key, source_type="order_refund", source_id=order.id))

    # Бонусы, списанные при оплате, возвращаются пропорционально возвращённым товарам.
    if Decimal(order.bonus_spent_total or 0) > 0 and not await db.scalar(select(BonusTransaction.id).where(BonusTransaction.idempotency_key == restore_key)):
        already_restored = await db.scalar(select(func.coalesce(func.sum(BonusTransaction.amount), 0)).where(
            BonusTransaction.account_id == account.id, BonusTransaction.transaction_type == "bonus_restore",
            BonusTransaction.source_type == "order_refund", BonusTransaction.source_id == order.id))
        target_restore = (Decimal(order.bonus_spent_total) * ratio).quantize(CENT, rounding=ROUND_HALF_UP)
        restore_delta = max(Decimal("0.00"), target_restore - Decimal(str(already_restored or 0)))
        if restore_delta:
            account.balance = Decimal(account.balance) + restore_delta
        db.add(BonusTransaction(account_id=account.id, transaction_type="bonus_restore", amount=restore_delta,
            idempotency_key=restore_key, source_type="order_refund", source_id=order.id))
    return delta
