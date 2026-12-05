import uuid
import re
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select, exists, delete, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_deps import require_permission
from app.db import get_db
from app.models.entities import (
    AuthActionToken, Cart, CartItem, LoyaltyAccount, Notification, Order,
    AuditLog, PromoCode, RefreshSession, StaffAccount, User, UserAddress, UserProfile,
)

router = APIRouter(prefix="/admin/customers", tags=["admin-customers"])


class CustomerUpdate(BaseModel):
    first_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)
    phone: str | None = Field(default=None, max_length=32)
    email: str | None = Field(default=None, max_length=320)
    is_active: bool | None = None


def clean_optional(value: str | None) -> str | None:
    value = value.strip() if value is not None else None
    return value or None


def validate_email(value: str | None) -> str | None:
    value = clean_optional(value)
    if value is not None and not re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value):
        raise HTTPException(status_code=422, detail="Некорректный email")
    return value.lower() if value else None


def parse_customer_id(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор покупателя")


def customer_name_subquery():
    profile_name = select(
        func.nullif(func.trim(func.concat_ws(" ", UserProfile.first_name, UserProfile.last_name)), "")
    ).where(UserProfile.user_id == User.id).limit(1).scalar_subquery()
    latest_order_name = (
        select(Order.customer_name_snapshot)
        .where(Order.user_id == User.id)
        .order_by(Order.created_at.desc())
        .limit(1)
        .scalar_subquery()
    )
    return func.coalesce(profile_name, latest_order_name)


@router.get("", dependencies=[Depends(require_permission("customers.read"))])
async def list_customers(
    q: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=25, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    # Staff accounts are intentionally excluded from the customer directory.
    conditions = [
        ~exists(select(StaffAccount.id).where(StaffAccount.user_id == User.id)),
        or_(User.email.is_(None), ~User.email.like("deleted+%@deleted.invalid")),
    ]
    if q and q.strip():
        term = f"%{q.strip()}%"
        has_matching_order = exists(select(Order.id).where(
            Order.user_id == User.id,
            or_(
                Order.customer_name_snapshot.ilike(term),
                Order.customer_phone_snapshot.ilike(term),
                Order.customer_email_snapshot.ilike(term),
            ),
        ))
        conditions.append(or_(
            User.email.ilike(term),
            User.phone.ilike(term),
            customer_name_subquery().ilike(term),
            has_matching_order,
        ))

    total = await db.scalar(select(func.count(User.id)).where(*conditions)) or 0
    name_expr = customer_name_subquery()
    order_count_expr = select(func.count(Order.id)).where(Order.user_id == User.id).scalar_subquery()
    last_order_expr = select(func.max(Order.created_at)).where(Order.user_id == User.id).scalar_subquery()
    rows = (await db.execute(
        select(User, name_expr.label("customer_name"), order_count_expr.label("orders_count"),
               last_order_expr.label("last_order_at"))
        .where(*conditions)
        .order_by(User.created_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    )).all()

    return {
        "items": [{
            "id": str(user.id),
            "name": customer_name,
            "phone": user.phone,
            "email": user.email,
            "is_active": user.is_active,
            "is_phone_verified": user.is_phone_verified,
            "is_email_verified": user.is_email_verified,
            "created_at": user.created_at.isoformat(),
            "orders_count": int(orders_count or 0),
            "last_order_at": last_order.isoformat() if last_order else None,
        } for user, customer_name, orders_count, last_order in rows],
        "page": page,
        "page_size": page_size,
        "total": total,
    }


@router.get("/{customer_id}", dependencies=[Depends(require_permission("customers.read"))])
async def get_customer(customer_id: str, db: AsyncSession = Depends(get_db)):
    parsed_id = parse_customer_id(customer_id)
    user = await db.scalar(select(User).where(
        User.id == parsed_id,
        ~exists(select(StaffAccount.id).where(StaffAccount.user_id == User.id)),
        or_(User.email.is_(None), ~User.email.like("deleted+%@deleted.invalid")),
    ))
    if user is None:
        raise HTTPException(status_code=404, detail="Покупатель не найден")

    orders = (await db.execute(
        select(Order).where(Order.user_id == user.id).order_by(Order.created_at.desc()).limit(50)
    )).scalars().all()
    addresses = (await db.execute(
        select(UserAddress).where(UserAddress.user_id == user.id)
        .order_by(UserAddress.is_default.desc(), UserAddress.created_at.desc())
    )).scalars().all()
    profile = await db.scalar(select(UserProfile).where(UserProfile.user_id == user.id))
    profile_name = " ".join(part for part in (profile.first_name, profile.last_name) if part) if profile else None
    latest_name = profile_name or (orders[0].customer_name_snapshot if orders else None)

    return {
        "id": str(user.id),
        "name": latest_name,
        "first_name": profile.first_name if profile else None,
        "last_name": profile.last_name if profile else None,
        "phone": user.phone,
        "email": user.email,
        "is_active": user.is_active,
        "is_phone_verified": user.is_phone_verified,
        "is_email_verified": user.is_email_verified,
        "created_at": user.created_at.isoformat(),
        "orders": [{
            "id": str(order.id),
            "order_number": order.order_number,
            "status": order.status.value,
            "payment_status": order.payment_status.value,
            "grand_total": str(order.grand_total),
            "currency": order.currency,
            "created_at": order.created_at.isoformat(),
        } for order in orders],
        "addresses": [{
            "id": str(address.id),
            "title": address.title,
            "recipient_name": address.recipient_name,
            "phone": address.phone,
            "country": address.country,
            "region": address.region,
            "city": address.city,
            "postal_code": address.postal_code,
            "address_line": address.address_line,
            "is_default": address.is_default,
        } for address in addresses],
    }


@router.patch("/{customer_id}")
async def update_customer(
    customer_id: str, payload: CustomerUpdate,
    staff: StaffAccount = Depends(require_permission("customers.write")),
    db: AsyncSession = Depends(get_db),
):
    parsed_id = parse_customer_id(customer_id)
    user = await db.scalar(select(User).where(
        User.id == parsed_id,
        ~exists(select(StaffAccount.id).where(StaffAccount.user_id == User.id)),
        or_(User.email.is_(None), ~User.email.like("deleted+%@deleted.invalid")),
    ))
    if user is None:
        raise HTTPException(status_code=404, detail="Покупатель не найден")

    values = payload.model_dump(exclude_unset=True)
    if "phone" in values:
        user.phone = clean_optional(values["phone"])
        if user.phone is None:
            user.is_phone_verified = False
    if "email" in values:
        user.email = validate_email(values["email"])
        if user.email is None:
            user.is_email_verified = False
    if user.phone is None and user.email is None:
        raise HTTPException(status_code=422, detail="У пользователя должен остаться телефон или email")
    if "is_active" in values and values["is_active"] is not None:
        user.is_active = values["is_active"]

    if "first_name" in values or "last_name" in values:
        profile = await db.scalar(select(UserProfile).where(UserProfile.user_id == user.id))
        if profile is None:
            profile = UserProfile(user_id=user.id)
            db.add(profile)
        if "first_name" in values:
            profile.first_name = clean_optional(values["first_name"])
        if "last_name" in values:
            profile.last_name = clean_optional(values["last_name"])

    db.add(AuditLog(
        actor_user_id=staff.user_id, action="customer.updated", entity_type="customer",
        entity_id=user.id, details={"fields": sorted(values.keys())},
    ))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Телефон или email уже используется другим аккаунтом")
    await db.refresh(user)
    return {"id": str(user.id), "phone": user.phone, "email": user.email, "is_active": user.is_active}


@router.delete("/{customer_id}")
async def delete_customer(
    customer_id: str, staff: StaffAccount = Depends(require_permission("customers.delete")),
    db: AsyncSession = Depends(get_db),
):
    """Anonymize and deactivate a customer while retaining financial/order references."""
    parsed_id = parse_customer_id(customer_id)
    user = await db.scalar(select(User).where(
        User.id == parsed_id,
        ~exists(select(StaffAccount.id).where(StaffAccount.user_id == User.id)),
        or_(User.email.is_(None), ~User.email.like("deleted+%@deleted.invalid")),
    ))
    if user is None:
        raise HTTPException(status_code=404, detail="Покупатель не найден")

    # Keep the user row because orders, payments, loyalty and audit records have
    # restrictive foreign keys. Remove login/contact data and private account data.
    user.is_active = False
    user.phone = None
    user.email = f"deleted+{user.id.hex}@deleted.invalid"
    user.password_hash = None
    user.is_phone_verified = False
    user.is_email_verified = False
    user.referral_code = None

    profile = await db.scalar(select(UserProfile).where(UserProfile.user_id == user.id))
    if profile:
        profile.first_name = None
        profile.last_name = None
        profile.middle_name = None
        profile.birth_date = None
    await db.execute(delete(UserAddress).where(UserAddress.user_id == user.id))
    carts = select(Cart.id).where(Cart.user_id == user.id)
    await db.execute(delete(CartItem).where(CartItem.cart_id.in_(carts)))
    await db.execute(delete(Cart).where(Cart.user_id == user.id))
    await db.execute(delete(AuthActionToken).where(AuthActionToken.user_id == user.id))
    await db.execute(delete(RefreshSession).where(RefreshSession.user_id == user.id))
    await db.execute(delete(Notification).where(Notification.user_id == user.id))
    await db.execute(
        update(PromoCode).where(PromoCode.owner_user_id == user.id).values(owner_user_id=None)
    )
    loyalty = await db.scalar(select(LoyaltyAccount).where(LoyaltyAccount.user_id == user.id))
    if loyalty is not None:
        loyalty.balance = 0

    db.add(AuditLog(
        actor_user_id=staff.user_id, action="customer.anonymized", entity_type="customer",
        entity_id=user.id, details={"orders_retained": True},
    ))
    await db.commit()
    return {"id": str(user.id), "deleted": True, "account_data_removed": True}
