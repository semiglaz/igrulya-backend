import uuid
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select, update, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db import get_db
from app.models.entities import User, UserAddress

router = APIRouter(prefix="/users/addresses", tags=["customer-addresses"])


class AddressCreate(BaseModel):
    title: str = Field(min_length=1, max_length=100)
    recipient_name: str = Field(min_length=2, max_length=200)
    phone: str = Field(min_length=7, max_length=32)
    country: str = Field(default="RU", min_length=2, max_length=2)
    region: str | None = Field(default=None, max_length=120)
    city: str = Field(min_length=1, max_length=120)
    postal_code: str | None = Field(default=None, max_length=20)
    address_line: str = Field(min_length=3, max_length=500)
    is_default: bool = False


class AddressUpdate(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=100)
    recipient_name: str | None = Field(default=None, min_length=2, max_length=200)
    phone: str | None = Field(default=None, min_length=7, max_length=32)
    country: str | None = Field(default=None, min_length=2, max_length=2)
    region: str | None = Field(default=None, max_length=120)
    city: str | None = Field(default=None, min_length=1, max_length=120)
    postal_code: str | None = Field(default=None, max_length=20)
    address_line: str | None = Field(default=None, min_length=3, max_length=500)
    is_default: bool | None = None


def serialize(address: UserAddress) -> dict:
    return {"id": str(address.id), "title": address.title,
            "recipient_name": address.recipient_name, "phone": address.phone,
            "country": address.country, "region": address.region,
            "city": address.city, "postal_code": address.postal_code,
            "address_line": address.address_line, "is_default": address.is_default}


async def clear_default(db: AsyncSession, user_id: uuid.UUID, except_id: uuid.UUID | None = None):
    query = update(UserAddress).where(UserAddress.user_id == user_id, UserAddress.is_default.is_(True))
    if except_id:
        query = query.where(UserAddress.id != except_id)
    await db.execute(query.values(is_default=False))


@router.get("")
async def list_addresses(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(UserAddress).where(UserAddress.user_id == user.id)
                             .order_by(UserAddress.is_default.desc(), UserAddress.created_at.desc()))).scalars().all()
    return [serialize(x) for x in rows]


@router.post("", status_code=201)
async def create_address(payload: AddressCreate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    existing_count = await db.scalar(select(func.count(UserAddress.id)).where(UserAddress.user_id == user.id)) or 0
    values = payload.model_dump()
    if payload.is_default or existing_count == 0:
        await clear_default(db, user.id)
        values["is_default"] = True
    address = UserAddress(user_id=user.id, **values)
    db.add(address)
    await db.commit()
    await db.refresh(address)
    return serialize(address)


@router.patch("/{address_id}")
async def update_address(address_id: str, payload: AddressUpdate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        parsed = uuid.UUID(address_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор адреса")
    address = await db.scalar(select(UserAddress).where(UserAddress.id == parsed, UserAddress.user_id == user.id).with_for_update())
    if address is None:
        raise HTTPException(status_code=404, detail="Адрес не найден")
    values = payload.model_dump(exclude_unset=True)
    required_fields = {"title", "recipient_name", "phone", "country", "city", "address_line"}
    if any(key in values and values[key] is None for key in required_fields):
        raise HTTPException(status_code=422, detail="Обязательные поля адреса не могут быть null")
    if values.get("is_default"):
        await clear_default(db, user.id, address.id)
    for key, value in values.items():
        setattr(address, key, value)
    await db.commit()
    await db.refresh(address)
    return serialize(address)


@router.delete("/{address_id}", status_code=204)
async def delete_address(address_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    try:
        parsed = uuid.UUID(address_id)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор адреса")
    address = await db.scalar(select(UserAddress).where(UserAddress.id == parsed, UserAddress.user_id == user.id))
    if address is None:
        raise HTTPException(status_code=404, detail="Адрес не найден")
    was_default = address.is_default
    await db.delete(address)
    if was_default:
        replacement = await db.scalar(
            select(UserAddress).where(UserAddress.user_id == user.id, UserAddress.id != parsed)
            .order_by(UserAddress.created_at.asc()).limit(1).with_for_update()
        )
        if replacement is not None:
            replacement.is_default = True
    await db.commit()
    return None
