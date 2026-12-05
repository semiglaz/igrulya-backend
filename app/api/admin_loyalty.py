import uuid
import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import func, or_, select, cast, String, exists
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_deps import require_permission
from app.db import get_db
from app.models.entities import (
    AuditLog, BonusTransaction, LoyaltyAccount, Referral,
    StaffAccount, User, UserProfile, PromoCode, AppSetting, PromoCodeUsage,
)

router = APIRouter(prefix="/admin/loyalty", tags=["admin-loyalty"])


class BonusGrantRequest(BaseModel):
    amount: Decimal = Field(gt=0, le=1000000, max_digits=12, decimal_places=2)
    comment: str = Field(min_length=3, max_length=500)
    idempotency_key: str = Field(min_length=8, max_length=80)


def _uuid(value: str, label: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"Некорректный идентификатор: {label}") from exc


class CashbackRateRequest(BaseModel):
    rate: Decimal = Field(ge=0, le=100, max_digits=5, decimal_places=2)


class PromoCodeCreateRequest(BaseModel):
    code: str = Field(min_length=3, max_length=40)
    discount_type: str = Field(pattern="^(percent|amount)$")
    discount_value: Decimal = Field(gt=0, le=1000000, max_digits=12, decimal_places=2)
    starts_at: datetime
    ends_at: datetime
    is_active: bool = True

    model_config = ConfigDict(str_strip_whitespace=True)


class PromoCodeUpdateRequest(BaseModel):
    code: str | None = Field(default=None, min_length=3, max_length=40)
    discount_type: str | None = Field(default=None, pattern="^(percent|amount)$")
    discount_value: Decimal | None = Field(default=None, gt=0, le=1000000, max_digits=12, decimal_places=2)
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    is_active: bool | None = None

    model_config = ConfigDict(str_strip_whitespace=True)


def _promo_time(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise HTTPException(status_code=422, detail=f"{field}: требуется дата со смещением часового пояса")
    return value.astimezone(timezone.utc)


def _promo_payload(promo: PromoCode, usage_count: int = 0) -> dict:
    return {
        "id": str(promo.id), "code": promo.code,
        "discount_type": promo.discount_type or "percent",
        "discount_value": str(promo.discount_percent),
        "starts_at": promo.starts_at.isoformat() if promo.starts_at else None,
        "ends_at": promo.ends_at.isoformat() if promo.ends_at else None,
        "is_active": promo.is_active, "is_used": promo.used_order_id is not None or usage_count > 0,
        "usage_count": usage_count, "used_order_id": str(promo.used_order_id) if promo.used_order_id else None,
        "created_at": promo.created_at.isoformat(),
    }


@router.get("/cashback-rate", dependencies=[Depends(require_permission("loyalty.read"))])
async def get_cashback_rate(db: AsyncSession = Depends(get_db)):
    setting = await db.get(AppSetting, "cashback_percent")
    return {"rate": setting.value if setting else "5.00"}


@router.put("/cashback-rate", dependencies=[Depends(require_permission("loyalty.write"))])
async def update_cashback_rate(payload: CashbackRateRequest, db: AsyncSession = Depends(get_db)):
    setting = await db.get(AppSetting, "cashback_percent")
    value = format(payload.rate.quantize(Decimal("0.01")), "f")
    if setting is None:
        setting = AppSetting(key="cashback_percent", value=value)
        db.add(setting)
    else:
        setting.value = value
    await db.commit()
    return {"rate": value}


@router.get("/promo-codes", dependencies=[Depends(require_permission("loyalty.read"))])
async def list_crm_promo_codes(db: AsyncSession = Depends(get_db)):
    promos = (await db.execute(select(PromoCode).where(PromoCode.promo_type == "crm").order_by(PromoCode.created_at.desc()))).scalars().all()
    items = []
    for promo in promos:
        count = await db.scalar(select(func.count(PromoCodeUsage.id)).where(PromoCodeUsage.promo_code_id == promo.id)) or 0
        items.append(_promo_payload(promo, int(count)))
    return {"items": items}


@router.post("/promo-codes", status_code=201, dependencies=[Depends(require_permission("loyalty.write"))])
async def create_crm_promo_code(payload: PromoCodeCreateRequest, db: AsyncSession = Depends(get_db)):
    code = payload.code.strip().upper()
    if not re.fullmatch(r"[A-Z0-9_-]{3,40}", code):
        raise HTTPException(status_code=422, detail="Код: допустимы латинские буквы, цифры, дефис и подчёркивание")
    if payload.discount_type == "percent" and payload.discount_value > 100:
        raise HTTPException(status_code=422, detail="Процент скидки не может превышать 100")
    starts = _promo_time(payload.starts_at, "starts_at")
    ends = _promo_time(payload.ends_at, "ends_at")
    if starts >= ends:
        raise HTTPException(status_code=422, detail="Дата окончания должна быть позже даты начала")
    promo = PromoCode(owner_user_id=None, code=code, discount_percent=payload.discount_value,
                      discount_type=payload.discount_type, promo_type="crm",
                      starts_at=starts, ends_at=ends, is_active=payload.is_active)
    db.add(promo)
    try:
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(status_code=409, detail="Промокод с таким кодом уже существует") from exc
        raise
    await db.refresh(promo)
    return _promo_payload(promo, 0)


@router.patch("/promo-codes/{promo_id}", dependencies=[Depends(require_permission("loyalty.write"))])
async def update_crm_promo_code(promo_id: str, payload: PromoCodeUpdateRequest, db: AsyncSession = Depends(get_db)):
    promo = await db.get(PromoCode, _uuid(promo_id, "promo_id"))
    if promo is None or promo.promo_type != "crm":
        raise HTTPException(status_code=404, detail="CRM-промокод не найден")
    values = payload.model_dump(exclude_unset=True)
    usage_count = await db.scalar(select(func.count(PromoCodeUsage.id)).where(PromoCodeUsage.promo_code_id == promo.id)) or 0
    if (promo.used_order_id is not None or usage_count > 0) and any(k != "is_active" for k in values):
        raise HTTPException(status_code=409, detail="Использованный промокод нельзя редактировать; можно только отключить")
    if "code" in values and values["code"] is not None:
        code = values["code"].strip().upper()
        if not re.fullmatch(r"[A-Z0-9_-]{3,40}", code):
            raise HTTPException(status_code=422, detail="Код: допустимы латинские буквы, цифры, дефис и подчёркивание")
        values["code"] = code
    if "discount_value" in values and values["discount_value"] is not None:
        values["discount_percent"] = values.pop("discount_value")
    if "starts_at" in values and values["starts_at"] is not None:
        values["starts_at"] = _promo_time(values["starts_at"], "starts_at")
    if "ends_at" in values and values["ends_at"] is not None:
        values["ends_at"] = _promo_time(values["ends_at"], "ends_at")
    discount_type = values.get("discount_type", promo.discount_type or "percent")
    discount_value = values.get("discount_percent", promo.discount_percent)
    if discount_type == "percent" and Decimal(discount_value) > 100:
        raise HTTPException(status_code=422, detail="Процент скидки не может превышать 100")
    starts = values.get("starts_at", promo.starts_at)
    ends = values.get("ends_at", promo.ends_at)
    if starts and ends and starts >= ends:
        raise HTTPException(status_code=422, detail="Дата окончания должна быть позже даты начала")
    for key, value in values.items(): setattr(promo, key, value)
    try:
        await db.commit()
    except Exception as exc:
        await db.rollback()
        if "unique" in str(exc).lower() or "duplicate" in str(exc).lower():
            raise HTTPException(status_code=409, detail="Промокод с таким кодом уже существует") from exc
        raise
    await db.refresh(promo)
    return _promo_payload(promo, int(usage_count))


@router.post("/promo-codes/delete-expired", dependencies=[Depends(require_permission("loyalty.write"))])
async def delete_expired_crm_promo_codes(db: AsyncSession = Depends(get_db)):
    """Delete expired, unused CRM promo codes; retain used codes for order history."""
    now = datetime.now(timezone.utc)
    promos = (await db.execute(
        select(PromoCode).where(
            PromoCode.promo_type == "crm",
            PromoCode.ends_at < now,
        ).with_for_update()
    )).scalars().all()
    deleted = 0
    skipped_used = 0
    for promo in promos:
        usage_count = await db.scalar(
            select(func.count(PromoCodeUsage.id)).where(PromoCodeUsage.promo_code_id == promo.id)
        ) or 0
        if promo.used_order_id is not None or usage_count > 0:
            skipped_used += 1
            continue
        await db.delete(promo)
        deleted += 1
    await db.commit()
    return {"deleted": deleted, "skipped_used": skipped_used}


@router.delete("/promo-codes/{promo_id}", dependencies=[Depends(require_permission("loyalty.write"))])
async def delete_crm_promo_code(promo_id: str, db: AsyncSession = Depends(get_db)):
    promo = await db.get(PromoCode, _uuid(promo_id, "promo_id"))
    if promo is None or promo.promo_type != "crm":
        raise HTTPException(status_code=404, detail="CRM-промокод не найден")
    usage_count = await db.scalar(select(func.count(PromoCodeUsage.id)).where(PromoCodeUsage.promo_code_id == promo.id)) or 0
    if promo.used_order_id is not None or usage_count > 0:
        raise HTTPException(status_code=409, detail="Использованный промокод нельзя удалить; отключите его")
    await db.delete(promo)
    await db.commit()
    return {"id": promo_id, "deleted": True}


@router.get("/accounts", dependencies=[Depends(require_permission("loyalty.read"))])
async def list_loyalty_accounts(
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    conditions = [User.is_active.is_(True), ~exists(select(StaffAccount.id).where(StaffAccount.user_id == User.id))]
    if q and q.strip():
        term = f"%{q.strip()}%"
        conditions.append(or_(User.email.ilike(term), User.phone.ilike(term), cast(User.id, String).ilike(term)))
    total = await db.scalar(select(func.count(User.id)).where(*conditions)) or 0
    rate_setting = await db.get(AppSetting, "cashback_percent")
    current_rate = rate_setting.value if rate_setting else "5.00"
    referrals_count = select(func.count(Referral.id)).where(Referral.referrer_user_id == User.id).scalar_subquery()
    rows = (await db.execute(
        select(User, LoyaltyAccount, UserProfile, referrals_count.label("referrals_count"))
        .outerjoin(LoyaltyAccount, LoyaltyAccount.user_id == User.id)
        .outerjoin(UserProfile, UserProfile.user_id == User.id)
        .where(*conditions)
        .order_by(User.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).all()
    return {
        "items": [{
            "user_id": str(user.id), "email": user.email, "phone": user.phone,
            "first_name": profile.first_name if profile else None,
            "last_name": profile.last_name if profile else None,
            "account_id": str(account.id) if account else None,
            "balance": str(account.balance) if account else "0.00",
            "level": f"Единая ставка {current_rate}%",
            "referrals_count": int(count or 0),
        } for user, account, profile, count in rows],
        "page": page, "page_size": page_size, "total": int(total),
    }


@router.post("/accounts/{user_id}/bonus", status_code=201)
async def grant_bonus(
    user_id: str,
    payload: BonusGrantRequest,
    staff: StaffAccount = Depends(require_permission("loyalty.write")),
    db: AsyncSession = Depends(get_db),
):
    parsed_user_id = _uuid(user_id, "user_id")
    user = await db.scalar(select(User).where(User.id == parsed_user_id, User.is_active.is_(True)).with_for_update())
    if user is None or await db.scalar(select(StaffAccount.id).where(StaffAccount.user_id == user.id)) is not None:
        raise HTTPException(status_code=404, detail="Активный покупатель не найден")
    digest = hashlib.sha256(f"{staff.user_id}:{user.id}:{payload.idempotency_key}".encode("utf-8")).hexdigest()
    idempotency_key = f"crm-bonus:{digest}"
    previous = await db.scalar(select(BonusTransaction).where(BonusTransaction.idempotency_key == idempotency_key))
    account = await db.scalar(select(LoyaltyAccount).where(LoyaltyAccount.user_id == user.id).with_for_update())
    if previous is not None:
        return {"user_id": str(user.id), "balance": str(account.balance if account else "0.00"),
                "amount_added": str(previous.amount), "duplicate": True}
    if account is None:
        account = LoyaltyAccount(user_id=user.id, level_id=None, balance=Decimal("0.00"))
        db.add(account)
        await db.flush()
    account.balance = Decimal(account.balance) + payload.amount
    transaction = BonusTransaction(
        account_id=account.id, transaction_type="admin_credit", amount=payload.amount,
        idempotency_key=idempotency_key, source_type="admin", source_id=staff.user_id,
    )
    db.add(transaction)
    db.add(AuditLog(
        actor_user_id=staff.user_id, action="loyalty.bonus_granted", entity_type="loyalty_account",
        entity_id=account.id, details={"user_id": str(user.id), "amount": str(payload.amount),
                                     "comment": payload.comment.strip(), "new_balance": str(account.balance)},
    ))
    await db.commit()
    return {"user_id": str(user.id), "balance": str(account.balance), "amount_added": str(payload.amount), "duplicate": False}


@router.get("/referrals", dependencies=[Depends(require_permission("loyalty.read"))])
async def list_referrals(
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy.orm import aliased
    referrer = aliased(User)
    invited = aliased(User)
    query = select(Referral, referrer, invited).join(referrer, referrer.id == Referral.referrer_user_id).join(invited, invited.id == Referral.invited_user_id)
    conditions = []
    if q and q.strip():
        term = f"%{q.strip()}%"
        conditions.append(or_(Referral.referral_code.ilike(term), referrer.email.ilike(term), referrer.phone.ilike(term), invited.email.ilike(term), invited.phone.ilike(term)))
    if conditions:
        query = query.where(*conditions)
    count_query = select(func.count(Referral.id)).select_from(Referral).join(referrer, referrer.id == Referral.referrer_user_id).join(invited, invited.id == Referral.invited_user_id)
    if conditions:
        count_query = count_query.where(*conditions)
    total = await db.scalar(count_query)
    rows = (await db.execute(query.order_by(Referral.created_at.desc()).offset((page - 1) * page_size).limit(page_size))).all()
    return {
        "items": [{
            "id": str(ref.id), "referral_code": ref.referral_code, "status": ref.status,
            "created_at": ref.created_at.isoformat(),
            "referrer": {"id": str(source.id), "email": source.email, "phone": source.phone},
            "invited": {"id": str(target.id), "email": target.email, "phone": target.phone},
        } for ref, source, target in rows],
        "page": page, "page_size": page_size, "total": int(total or 0),
    }
