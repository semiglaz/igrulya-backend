import uuid
import os
import tempfile
from pathlib import Path
from fastapi import APIRouter, Depends, HTTPException, Query, UploadFile, File
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_user
from app.db import get_db
from app.services.telegram_notifications import enqueue_order_event
from app.models.entities import (
    Order, OrderItem, OrderStatusHistory, User, LoyaltyAccount,
    Referral, PromoCode, UserProfile, ProductReview, AppSetting,
    OrderStatus, Payment, PaymentStatus, StockReservation, StockBalance,
    Shipment, ShipmentStatus, UserConsent, ReviewMediaUpload,
)
from app.services.referrals import ensure_user_referral_code
from app.core.config import settings
from app.api.catalog import image_public_url
from app.services.phone import normalize_phone_number, phone_lookup_variants
from app.services.review_media import (
    MAX_FILES_PER_USER_PER_24H,
    MAX_BYTES_PER_USER_PER_24H,
    review_media_quota_allows,
)
from pydantic import BaseModel, EmailStr, Field
from datetime import datetime, timedelta, timezone

router = APIRouter(prefix="/users", tags=["customer-account"])


def parse_uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор заказа")


class ProfileUpdate(BaseModel):
    email: EmailStr | None = None
    phone: str | None = Field(default=None, min_length=7, max_length=32)
    first_name: str | None = Field(default=None, max_length=100)
    last_name: str | None = Field(default=None, max_length=100)


class MarketingConsentUpdate(BaseModel):
    enabled: bool


class ReviewCreate(BaseModel):
    product_id: str
    rating: int = Field(ge=1, le=5)
    text: str = Field(min_length=3, max_length=2000)
    media_urls: list[str] = Field(default_factory=list, max_length=5)
    publication_consent: dict = Field(default_factory=dict)
    dissemination_consent_accepted: bool = False
    public_display_name: str | None = Field(default=None, max_length=80)



@router.get("/profile")
async def get_my_profile(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    profile = await db.scalar(select(UserProfile).where(UserProfile.user_id == user.id))
    return {"id": str(user.id), "email": user.email, "phone": user.phone,
            "first_name": profile.first_name if profile else None,
            "last_name": profile.last_name if profile else None,
            "is_email_verified": user.is_email_verified, "is_phone_verified": user.is_phone_verified}


@router.get("/consents/marketing")
async def get_marketing_consent(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    latest = await db.scalar(select(UserConsent).where(
        UserConsent.user_id == user.id, UserConsent.consent_type == "marketing"
    ).order_by(UserConsent.occurred_at.desc(), UserConsent.created_at.desc()).limit(1))
    return {"enabled": bool(latest and latest.action == "granted"),
            "version": latest.document_version if latest else None,
            "updated_at": latest.occurred_at.isoformat() if latest else None}


@router.put("/consents/marketing")
async def update_marketing_consent(payload: MarketingConsentUpdate, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    now = datetime.now(timezone.utc)
    action = "granted" if payload.enabled else "withdrawn"
    db.add(UserConsent(user_id=user.id, consent_type="marketing", document_version="2026-11-30",
                       action=action, details={"channel": "email"}, source="account_settings", occurred_at=now))
    user.marketing_consent_at = now if payload.enabled else None
    await db.commit()
    return {"enabled": payload.enabled, "version": "2026-11-30", "updated_at": now.isoformat()}


@router.patch("/me")
async def update_my_profile(
    payload: ProfileUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if payload.email is not None:
        email = str(payload.email).strip().lower()
        duplicate = await db.scalar(select(User.id).where(func.lower(User.email) == email, User.id != user.id))
        if duplicate:
            raise HTTPException(status_code=409, detail="Этот email уже используется")
        user.email = email
        user.is_email_verified = False
    if payload.phone is not None:
        try:
            phone = normalize_phone_number(payload.phone)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        if phone is None:
            raise HTTPException(status_code=422, detail="Укажите корректный телефон")
        duplicate = await db.scalar(select(User.id).where(User.phone.in_(phone_lookup_variants(phone)), User.id != user.id))
        if duplicate:
            raise HTTPException(status_code=409, detail="Этот телефон уже используется")
        user.phone = phone
        user.is_phone_verified = False
    profile = await db.scalar(select(UserProfile).where(UserProfile.user_id == user.id).with_for_update())
    if profile is None:
        profile = UserProfile(user_id=user.id)
        db.add(profile)
    if payload.first_name is not None: profile.first_name = payload.first_name.strip() or None
    if payload.last_name is not None: profile.last_name = payload.last_name.strip() or None
    await db.commit()
    return {"id": str(user.id), "email": user.email, "phone": user.phone,
            "first_name": profile.first_name, "last_name": profile.last_name,
            "is_email_verified": user.is_email_verified, "is_phone_verified": user.is_phone_verified}


@router.get("/orders/{order_id}/reviews")
async def get_order_reviews(
    order_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    order = await db.scalar(select(Order).where(Order.id == parse_uuid(order_id), Order.user_id == user.id))
    if order is None: raise HTTPException(status_code=404, detail="Заказ не найден")
    rows = (await db.execute(select(ProductReview.product_id).where(
        ProductReview.user_id == user.id, ProductReview.order_id == order.id
    ))).scalars().all()
    return {"reviewed_product_ids": [str(x) for x in rows]}


@router.post("/orders/{order_id}/reviews/media", status_code=201)
async def upload_review_media(
    order_id: str, product_id: str = Query(...), file: UploadFile = File(...),
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
):
    user_id = user.id
    parsed_order_id = parse_uuid(order_id)
    pid = parse_uuid(product_id)
    order = await db.scalar(select(Order).where(Order.id == parsed_order_id, Order.user_id == user_id))
    if order is None or order.status != "completed":
        raise HTTPException(status_code=409, detail="Медиа можно прикрепить к отзыву завершённого заказа")
    purchased = await db.scalar(select(OrderItem.id).where(OrderItem.order_id == order.id, OrderItem.product_id == pid))
    if purchased is None:
        raise HTTPException(status_code=400, detail="Товар не входит в этот заказ")
    allowed = {
        "image/jpeg": (".jpg", lambda b: b.startswith(b"\xff\xd8\xff"), 10 * 1024 * 1024),
        "image/png": (".png", lambda b: b.startswith(b"\x89PNG\r\n\x1a\n"), 10 * 1024 * 1024),
        "image/webp": (".webp", lambda b: len(b) >= 12 and b[:4] == b"RIFF" and b[8:12] == b"WEBP", 10 * 1024 * 1024),
        "video/mp4": (".mp4", lambda b: len(b) >= 12 and b[4:8] == b"ftyp", 50 * 1024 * 1024),
        "video/webm": (".webm", lambda b: b.startswith(bytes.fromhex("1a45dfa3")), 50 * 1024 * 1024),
    }
    info = allowed.get(file.content_type or "")
    if not info:
        raise HTTPException(status_code=415, detail="Поддерживаются JPG, PNG, WebP, MP4 и WebM")
    ext, check, limit = info
    data = await file.read(limit + 1)
    if not data or len(data) > limit or not check(data):
        raise HTTPException(status_code=413 if len(data) > limit else 415, detail="Файл пуст, слишком большой или имеет неверный формат")

    # Release the read transaction before filesystem work, then lock the order
    # and user rows to serialize concurrent uploads against the same quotas.
    await db.rollback()
    order = await db.scalar(
        select(Order).where(Order.id == parsed_order_id, Order.user_id == user_id).with_for_update()
    )
    if order is None or order.status != "completed":
        raise HTTPException(status_code=409, detail="Медиа можно прикрепить к отзыву завершённого заказа")
    purchased = await db.scalar(select(OrderItem.id).where(OrderItem.order_id == order.id, OrderItem.product_id == pid))
    if purchased is None:
        raise HTTPException(status_code=400, detail="Товар не входит в этот заказ")
    locked_user_id = await db.scalar(select(User.id).where(User.id == user_id).with_for_update())
    if locked_user_id is None:
        raise HTTPException(status_code=401, detail="Учётная запись недоступна")
    existing_review = await db.scalar(select(ProductReview.id).where(
        ProductReview.user_id == user_id,
        ProductReview.order_id == order.id,
        ProductReview.product_id == pid,
    ))
    if existing_review:
        raise HTTPException(status_code=409, detail="Отзыв на этот товар уже отправлен")

    now = datetime.now(timezone.utc)
    stats = await db.execute(select(
        func.count(ReviewMediaUpload.id),
        func.coalesce(func.sum(ReviewMediaUpload.size_bytes), 0),
    ).where(
        ReviewMediaUpload.user_id == user_id,
        ReviewMediaUpload.created_at >= now - timedelta(hours=24),
    ))
    files_last_24h, bytes_last_24h = stats.one()
    files_for_order_product = await db.scalar(select(func.count(ReviewMediaUpload.id)).where(
        ReviewMediaUpload.user_id == user_id,
        ReviewMediaUpload.order_id == order.id,
        ReviewMediaUpload.product_id == pid,
    )) or 0
    if not review_media_quota_allows(
        files_last_24h=files_last_24h,
        bytes_last_24h=bytes_last_24h,
        files_for_order_product=files_for_order_product,
        incoming_bytes=len(data),
    ):
        raise HTTPException(
            status_code=429,
            detail=(f"Достигнут лимит загрузки: не более {MAX_FILES_PER_USER_PER_24H} файлов "
                    f"и {MAX_BYTES_PER_USER_PER_24H // (1024 * 1024)} МБ за 24 часа; "
                    "к одному отзыву можно прикрепить не более 5 файлов"),
        )

    key = f"reviews/{user_id}/{uuid.uuid4().hex}{ext}"
    root = Path(settings.media_storage_path).resolve()
    target = (root / key).resolve()
    if root not in target.parents:
        raise HTTPException(status_code=400, detail="Недопустимый путь файла")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".review-upload-", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data); out.flush(); os.fsync(out.fileno())
        os.replace(temp, target)
        db.add(ReviewMediaUpload(
            user_id=user_id,
            order_id=order.id,
            product_id=pid,
            object_key=key,
            size_bytes=len(data),
        ))
        await db.commit()
    except Exception:
        await db.rollback()
        try:
            target.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    finally:
        try: os.unlink(temp)
        except OSError: pass
    return {"object_key": key, "url": image_public_url(key), "content_type": file.content_type, "size_bytes": len(data)}

@router.post("/orders/{order_id}/reviews", status_code=201)
async def create_order_review(
    order_id: str, payload: ReviewCreate, user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(Order.id == parse_uuid(order_id), Order.user_id == user.id).with_for_update())
    if order is None: raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.status != "completed":
        raise HTTPException(status_code=409, detail="Оставить отзыв можно после завершения заказа")
    await db.scalar(select(User.id).where(User.id == user.id).with_for_update())
    product_id = parse_uuid(payload.product_id)
    purchased = await db.scalar(select(OrderItem.id).where(
        OrderItem.order_id == order.id, OrderItem.product_id == product_id
    ))
    if purchased is None: raise HTTPException(status_code=400, detail="Товар не входит в этот заказ")
    existing = await db.scalar(select(ProductReview.id).where(
        ProductReview.user_id == user.id, ProductReview.order_id == order.id,
        ProductReview.product_id == product_id
    ))
    if existing: raise HTTPException(status_code=409, detail="Вы уже оставили отзыв на этот товар")
    if len(payload.media_urls) > 5:
        raise HTTPException(status_code=422, detail="Можно прикрепить не более 5 файлов")
    # Only accept media hosted by this API's own media endpoint.
    media = []
    uploads_by_url = {}
    media_prefix = settings.api_public_base_url.rstrip("/") + "/media/"
    for value in payload.media_urls:
        if not value.startswith(media_prefix):
            raise HTTPException(status_code=422, detail="Недопустимая ссылка на медиа")
        if value in uploads_by_url:
            raise HTTPException(status_code=422, detail="Один файл нельзя прикрепить повторно")
        object_key = value[len(media_prefix):]
        upload = await db.scalar(select(ReviewMediaUpload).where(
            ReviewMediaUpload.user_id == user.id,
            ReviewMediaUpload.order_id == order.id,
            ReviewMediaUpload.product_id == product_id,
            ReviewMediaUpload.object_key == object_key,
            ReviewMediaUpload.review_id.is_(None),
        ).with_for_update())
        if upload is None:
            raise HTTPException(status_code=422, detail="Медиа не загружено для этого заказа и товара")
        uploads_by_url[value] = upload
        media.append({"url": value, "type": "video" if value.lower().endswith((".mp4", ".webm")) else "image"})
    if not payload.dissemination_consent_accepted:
        raise HTTPException(status_code=422, detail="Подтвердите отдельное согласие на распространение персональных данных")
    allowed_keys = {"display_name", "review_text", "photos", "videos"}
    if set(payload.publication_consent) - allowed_keys:
        raise HTTPException(status_code=422, detail="Недопустимая категория разрешения на публикацию")
    consent = {key: bool(payload.publication_consent.get(key, False)) for key in allowed_keys}
    disallowed_media = [m for m in media if (m["type"] == "image" and not consent["photos"]) or (m["type"] == "video" and not consent["videos"])]
    media = [m for m in media if m not in disallowed_media]
    media_root = Path(settings.media_storage_path).resolve()
    for item in disallowed_media:
        upload = uploads_by_url[item["url"]]
        key = upload.object_key
        target = (media_root / key).resolve()
        if media_root in target.parents:
            try: target.unlink(missing_ok=True)
            except OSError: pass
        await db.delete(upload)
    review = ProductReview(user_id=user.id, order_id=order.id, product_id=product_id,
                           rating=payload.rating, text=payload.text.strip(), media=media,
                           publication_consent=consent, public_display_name=(payload.public_display_name or "").strip() or None, moderation_status="pending")
    db.add(review); await db.flush()
    for item in media:
        uploads_by_url[item["url"]].review_id = review.id
    db.add(UserConsent(user_id=user.id, consent_type="dissemination", document_version="2026-11-30",
                       action="granted", details={"review_id": str(review.id), "categories": consent,
                       "media_urls": [m["url"] for m in media]}, source="review_submission"))
    await db.commit(); await db.refresh(review)
    return {"id": str(review.id), "rating": review.rating, "text": review.text,
            "media": review.media, "moderation_status": review.moderation_status,
            "created_at": review.created_at.isoformat()}


@router.post("/orders/{order_id}/reviews/{product_id}/withdraw-publication")
async def withdraw_review_publication(order_id: str, product_id: str,
    user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    order = await db.scalar(select(Order).where(Order.id == parse_uuid(order_id), Order.user_id == user.id))
    if order is None: raise HTTPException(status_code=404, detail="Заказ не найден")
    review = await db.scalar(select(ProductReview).where(
        ProductReview.user_id == user.id, ProductReview.order_id == order.id,
        ProductReview.product_id == parse_uuid(product_id)
    ).with_for_update())
    if review is None: raise HTTPException(status_code=404, detail="Отзыв не найден")
    review.publication_consent = {"display_name": False, "review_text": False, "photos": False, "videos": False}
    media_root = Path(settings.media_storage_path).resolve()
    for item in (review.media or []):
        key = str(item.get("url", "")).split("/media/", 1)[-1]
        target = (media_root / key).resolve()
        if media_root in target.parents:
            try: target.unlink(missing_ok=True)
            except OSError: pass
    review.media = []
    db.add(UserConsent(user_id=user.id, consent_type="dissemination", document_version="2026-11-30",
                       action="withdrawn", details={"review_id": str(review.id)}, source="review_withdrawal"))
    await db.commit()
    return {"withdrawn": True, "message": "Разрешение на распространение данных этого отзыва отозвано"}


@router.get("/orders")
async def list_my_orders(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    conditions = [Order.user_id == user.id]
    total = await db.scalar(select(func.count(Order.id)).where(*conditions)) or 0
    rows = (await db.execute(
        select(Order).where(*conditions).order_by(Order.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size)
    )).scalars().all()
    return {"items": [{
        "id": str(o.id), "order_number": o.order_number,
        "status": o.status.value, "payment_status": o.payment_status.value,
        "grand_total": str(o.grand_total), "currency": o.currency,
        "created_at": o.created_at.isoformat(),
    } for o in rows], "page": page, "page_size": page_size, "total": total}


@router.get("/orders/{order_id}")
async def get_my_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(
        Order.id == parse_uuid(order_id), Order.user_id == user.id,
    ))
    if order is None:
        # Не раскрываем существование чужих заказов.
        raise HTTPException(status_code=404, detail="Заказ не найден")
    items = (await db.execute(select(OrderItem).where(OrderItem.order_id == order.id))).scalars().all()
    history = (await db.execute(
        select(OrderStatusHistory).where(OrderStatusHistory.order_id == order.id)
        .order_by(OrderStatusHistory.created_at)
    )).scalars().all()
    handed_over = await db.scalar(select(Shipment.id).where(
        Shipment.order_id == order.id,
        Shipment.status.in_([
            ShipmentStatus.HANDED_OVER, ShipmentStatus.IN_TRANSIT,
            ShipmentStatus.READY_FOR_PICKUP, ShipmentStatus.DELIVERED,
        ]),
    ).limit(1))
    can_cancel = order.status not in {
        OrderStatus.IN_TRANSIT, OrderStatus.SHIPPED,
        OrderStatus.READY_FOR_PICKUP, OrderStatus.COMPLETED,
        OrderStatus.CANCELLED,
    } and not handed_over
    return {
        "id": str(order.id), "order_number": order.order_number,
        "status": order.status.value, "payment_status": order.payment_status.value,
        "can_cancel": can_cancel,
        "subtotal": str(order.subtotal), "discount_total": str(order.discount_total),
        "delivery_total": str(order.delivery_total), "grand_total": str(order.grand_total),
        "currency": order.currency,
        "delivery_provider": order.delivery_provider,
        "delivery_point_code": order.delivery_point_code_snapshot,
        "delivery_address": order.delivery_address_snapshot,
        "reservation_expires_at": order.reserve_expires_at.isoformat() if order.reserve_expires_at else None,
        "created_at": order.created_at.isoformat(),
        "items": [{"product_id": str(x.product_id) if x.product_id else None,
                   "name": x.product_name_snapshot, "article": x.article_snapshot,
                   "unit_price": str(x.unit_price), "quantity": x.quantity,
                   "line_total": str(x.line_total)} for x in items],
        "status_history": [{"status": x.new_status, "comment": x.comment,
                            "created_at": x.created_at.isoformat()} for x in history],
    }


@router.post("/orders/{order_id}/cancel")
async def cancel_my_order(
    order_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    order = await db.scalar(select(Order).where(
        Order.id == parse_uuid(order_id), Order.user_id == user.id,
    ).with_for_update())
    if order is None:
        raise HTTPException(status_code=404, detail="Заказ не найден")
    if order.status in {
        OrderStatus.IN_TRANSIT, OrderStatus.SHIPPED,
        OrderStatus.READY_FOR_PICKUP, OrderStatus.COMPLETED,
        OrderStatus.CANCELLED,
    }:
        raise HTTPException(status_code=409, detail="Заказ уже передан в доставку или завершён. Отменить его через личный кабинет нельзя")

    handed_over = await db.scalar(select(Shipment.id).where(
        Shipment.order_id == order.id,
        Shipment.status.in_([
            ShipmentStatus.HANDED_OVER, ShipmentStatus.IN_TRANSIT,
            ShipmentStatus.READY_FOR_PICKUP, ShipmentStatus.DELIVERED,
        ]),
    ).limit(1))
    if handed_over:
        raise HTTPException(status_code=409, detail="Заказ уже передан перевозчику. Отмена покупателем недоступна")

    old_status = order.status.value
    now = datetime.now(timezone.utc)
    reservations = (await db.execute(select(StockReservation).where(
        StockReservation.order_id == order.id,
        StockReservation.status.in_(["active", "confirmed"]),
        StockReservation.released_at.is_(None),
    ).with_for_update())).scalars().all()
    for reservation in reservations:
        balance = await db.scalar(select(StockBalance).where(
            StockBalance.warehouse_id == reservation.warehouse_id,
            StockBalance.product_id == reservation.product_id,
        ).with_for_update())
        if balance is None or balance.reserved_quantity < reservation.quantity:
            raise HTTPException(status_code=409, detail="Не удалось отменить заказ: складской резерв требует проверки")
        balance.reserved_quantity -= reservation.quantity
        reservation.status = "released"
        reservation.released_at = now

    payments = (await db.execute(select(Payment).where(
        Payment.order_id == order.id,
        Payment.status == PaymentStatus.PENDING,
    ).with_for_update())).scalars().all()
    for payment in payments:
        payment.status = PaymentStatus.CANCELED

    from app.services.loyalty_cancellation import release_order_benefits_on_cancellation
    await release_order_benefits_on_cancellation(db, order)
    order.status = OrderStatus.CANCELLED
    order.reserve_expires_at = None
    if order.payment_status == PaymentStatus.PENDING:
        order.payment_status = PaymentStatus.CANCELED
    db.add(OrderStatusHistory(
        order_id=order.id, old_status=old_status,
        new_status=OrderStatus.CANCELLED.value,
        comment="Покупатель отменил заказ до передачи в доставку",
        changed_by=user.id,
    ))
    await enqueue_order_event(db, order, "order.cancelled", dedupe_suffix=f"order.cancelled.customer.{order.id}")
    await db.commit()
    return {
        "id": str(order.id), "status": order.status.value,
        "payment_status": order.payment_status.value,
        "refund_required": order.payment_status in {PaymentStatus.SUCCEEDED, PaymentStatus.PARTIALLY_REFUNDED},
        "message": "Заказ отменён. Если он был оплачен, возврат необходимо оформить отдельно.",
    }


@router.get("/loyalty-referrals")
async def get_loyalty_referral_summary(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    locked_user = await db.scalar(select(User).where(User.id == user.id).with_for_update())
    if locked_user is None:
        raise HTTPException(status_code=404, detail="Пользователь не найден")
    referral_code = await ensure_user_referral_code(db, locked_user)
    account = await db.scalar(select(LoyaltyAccount).where(LoyaltyAccount.user_id == user.id))
    setting = await db.get(AppSetting, "cashback_percent")
    cashback_rate = setting.value if setting else "5.00"
    referrals_count = await db.scalar(
        select(func.count(Referral.id)).where(Referral.referrer_user_id == user.id)
    ) or 0
    promos = (await db.execute(
        select(PromoCode).where(PromoCode.owner_user_id == user.id)
        .order_by(PromoCode.created_at.desc())
    )).scalars().all()
    await db.commit()
    return {
        "referral_code": referral_code,
        "loyalty_level": "Единая бонусная программа",
        "loyalty_percent": cashback_rate,
        "bonus_balance": str(account.balance) if account else "0.00",
        "invited_count": int(referrals_count),
        "promo_codes_count": len(promos),
        "referrer_discount_percent": "10.00",
        "invited_discount_percent": "5.00",
        "promo_codes": [{
            "id": str(promo.id),
            "code": promo.code,
            "discount_percent": str(promo.discount_percent),
            "promo_type": promo.promo_type,
            "is_used": promo.used_order_id is not None,
            "is_active": promo.is_active,
            "created_at": promo.created_at.isoformat(),
        } for promo in promos],
    }
