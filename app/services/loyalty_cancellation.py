from decimal import Decimal
from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.entities import Order, PromoCode, PromoCodeUsage, LoyaltyAccount, BonusTransaction

async def release_order_benefits_on_cancellation(db: AsyncSession, order: Order) -> None:
    """Restore promo eligibility and spent bonuses when an order is cancelled."""
    if order.promo_code_snapshot:
        promo = await db.scalar(select(PromoCode).where(PromoCode.code == order.promo_code_snapshot).with_for_update())
        if promo is not None:
            if promo.promo_type == "crm":
                await db.execute(delete(PromoCodeUsage).where(PromoCodeUsage.promo_code_id == promo.id, PromoCodeUsage.order_id == order.id))
            elif promo.used_order_id == order.id:
                promo.used_order_id = None
    spent = Decimal(order.bonus_spent_total or 0)
    if spent > 0:
        key = f"order-bonus-cancel:{order.id}"
        if not await db.scalar(select(BonusTransaction.id).where(BonusTransaction.idempotency_key == key)):
            account = await db.scalar(select(LoyaltyAccount).where(LoyaltyAccount.user_id == order.user_id).with_for_update())
            if account is not None:
                account.balance = Decimal(account.balance) + spent
                db.add(BonusTransaction(account_id=account.id, transaction_type="bonus_restore", amount=spent,
                    idempotency_key=key, source_type="order_cancel", source_id=order.id))
