import secrets
import string

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import Order, OrderStatus, PromoCode, Referral, User


_ALPHABET = string.ascii_uppercase + string.digits


def make_code(prefix: str = "") -> str:
    return f"{prefix}{''.join(secrets.choice(_ALPHABET) for _ in range(8))}"


async def ensure_user_referral_code(db: AsyncSession, user: User) -> str:
    if user.referral_code:
        return user.referral_code
    for _ in range(8):
        candidate = make_code("IG-")
        exists = await db.scalar(select(User.id).where(User.referral_code == candidate))
        if not exists:
            user.referral_code = candidate
            await db.flush()
            return candidate
    raise RuntimeError("Не удалось создать уникальный реферальный код")


async def _new_promo_code(db: AsyncSession, prefix: str) -> str:
    for _ in range(8):
        candidate = make_code(prefix)
        exists = await db.scalar(select(PromoCode.id).where(PromoCode.code == candidate))
        if not exists:
            return candidate
    raise RuntimeError("Не удалось создать уникальный промокод")


async def attach_referral_on_registration(
    db: AsyncSession, invited_user: User, referral_code: str | None
) -> None:
    # Every customer receives a personal code to invite future customers.
    await ensure_user_referral_code(db, invited_user)
    if not referral_code:
        return
    normalized = referral_code.strip().upper()
    if not normalized:
        return
    referrer = await db.scalar(select(User).where(
        User.referral_code == normalized, User.is_active.is_(True)
    ).with_for_update())
    if referrer is None or referrer.id == invited_user.id:
        raise HTTPException(status_code=422, detail="Код приглашения не найден или недействителен")

    referral = Referral(
        referrer_user_id=referrer.id,
        invited_user_id=invited_user.id,
        referral_code=normalized,
        status="registered",
    )
    db.add(referral)
    await db.flush()

    # Referral rewards are deliberately deferred until the invited customer's
    # order is actually completed/collected. Registration only records the referral.


async def reward_referral_after_completed_order(db: AsyncSession, order: Order) -> bool:
    """Issue referral coupons once, only after the invited user's order is completed."""
    if order.status != OrderStatus.COMPLETED:
        return False
    referral = await db.scalar(select(Referral).where(
        Referral.invited_user_id == order.user_id,
        Referral.status == "registered",
    ).with_for_update())
    if referral is None:
        return False

    existing_codes = (await db.execute(select(PromoCode).where(
        PromoCode.source_referral_id == referral.id,
    ).with_for_update())).scalars().all()
    existing_owners = {code.owner_user_id for code in existing_codes}
    # Preserve legacy referral coupons if a referral was created by an older build.
    if referral.referrer_user_id not in existing_owners:
        db.add(PromoCode(
            owner_user_id=referral.referrer_user_id,
            code=await _new_promo_code(db, "IG10-"),
            discount_percent=10,
            promo_type="referral_reward",
            source_referral_id=referral.id,
        ))
    if referral.invited_user_id not in existing_owners:
        db.add(PromoCode(
            owner_user_id=referral.invited_user_id,
            code=await _new_promo_code(db, "IG5-"),
            discount_percent=5,
            promo_type="welcome",
            source_referral_id=referral.id,
        ))
    referral.status = "completed"
    await db.flush()
    return True
