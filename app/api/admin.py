import uuid
import hmac
import hashlib
import time
from datetime import datetime, timezone
from decimal import Decimal
from fastapi import APIRouter, Depends, HTTPException, Query, Request, UploadFile, File, Form
from sqlalchemy import select, func, delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload
from app.db import get_db
from app.models.entities import (
    Category, Product, ProductImage, Warehouse, StockBalance, StockMovement,
    StaffAccount, StaffRole, Role, User, Permission, RolePermission, AuditLog, RefreshSession, CartItem,
    StockReservation, ProductReview, OrderItem, PurchaseItem
)
from app.schemas.admin import (
    CategoryCreate, CategoryUpdate, ProductCreate, ProductUpdate,
    ProductImageOrderRequest,
    StockAdjustmentRequest,
    StaffCreateRequest, StaffRoleUpdateRequest, StaffStatusUpdateRequest
)
from app.api.admin_deps import require_permission
from app.api.deps import get_current_user
from app.core.security import hash_password
from app.core.config import settings
from app.services.pricing import calculate_discount_percent

router = APIRouter(prefix="/admin", tags=["admin"])

def parse_uuid(value: str, field: str):
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=422, detail=f"Некорректный UUID: {field}")

@router.get("/dashboard", dependencies=[Depends(require_permission("dashboard.read"))])
async def dashboard(db: AsyncSession = Depends(get_db)):
    products = await db.scalar(select(func.count(Product.id)).where(Product.is_archived.is_(False))) or 0
    categories = await db.scalar(select(func.count(Category.id)).where(Category.is_active.is_(True))) or 0
    warehouses = await db.scalar(select(func.count(Warehouse.id)).where(Warehouse.is_active.is_(True))) or 0
    return {"products_total": products, "active_categories": categories, "active_warehouses": warehouses}

@router.get("/categories", dependencies=[Depends(require_permission("products.read"))])
async def admin_categories(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(Category).order_by(Category.sort_order, Category.name))).scalars().all()
    return [{
        "id": str(x.id), "name": x.name, "slug": x.slug, "description": x.description,
        "parent_id": str(x.parent_id) if x.parent_id else None, "sort_order": x.sort_order,
        "is_active": x.is_active
    } for x in rows]

@router.post("/categories", status_code=201, dependencies=[Depends(require_permission("categories.write"))])
async def create_category(payload: CategoryCreate, db: AsyncSession = Depends(get_db)):
    parent_id = parse_uuid(payload.parent_id, "parent_id") if payload.parent_id else None
    if parent_id and await db.get(Category, parent_id) is None:
        raise HTTPException(status_code=404, detail="Родительская категория не найдена")
    obj = Category(**payload.model_dump(exclude={"parent_id"}), parent_id=parent_id)
    db.add(obj)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Категория с таким slug уже существует")
    await db.refresh(obj)
    return {"id": str(obj.id), "name": obj.name, "slug": obj.slug}

@router.patch("/categories/{category_id}", dependencies=[Depends(require_permission("categories.write"))])
async def update_category(category_id: str, payload: CategoryUpdate, db: AsyncSession = Depends(get_db)):
    obj = await db.get(Category, parse_uuid(category_id, "category_id"))
    if obj is None:
        raise HTTPException(status_code=404, detail="Категория не найдена")
    values = payload.model_dump(exclude_unset=True)
    if "parent_id" in values:
        values["parent_id"] = parse_uuid(values["parent_id"], "parent_id") if values["parent_id"] else None
        if values["parent_id"] == obj.id:
            raise HTTPException(status_code=422, detail="Категория не может быть родителем самой себе")
    for key, value in values.items():
        setattr(obj, key, value)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Конфликт уникальности или связей категории")
    await db.refresh(obj)
    return {"id": str(obj.id), "name": obj.name, "slug": obj.slug}

@router.get("/products", dependencies=[Depends(require_permission("products.read"))])
async def admin_products(
    q: str | None = Query(default=None, max_length=120),
    include_archived: bool = False,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    query = select(Product).options(selectinload(Product.images))
    if not include_archived:
        query = query.where(Product.is_archived.is_(False))
    if q:
        query = query.where(Product.name.ilike(f"%{q.strip()}%"))
    total = await db.scalar(select(func.count()).select_from(query.subquery())) or 0
    rows = (await db.execute(query.order_by(Product.created_at.desc()).offset((page-1)*page_size).limit(page_size))).scalars().all()
    return {
        "items": [{
            "id": str(p.id), "name": p.name, "article": p.article, "description": p.description,
            "category_id": str(p.category_id) if p.category_id else None,
            "retail_price": str(p.retail_price), "old_price": str(p.old_price) if p.old_price is not None else None,
            "discount_percent": calculate_discount_percent(p.old_price, p.retail_price), "purchase_price": str(p.purchase_price) if p.purchase_price is not None else None,
            "weight_grams": p.weight_grams,
            "length_cm": str(p.length_cm) if p.length_cm is not None else None,
            "width_cm": str(p.width_cm) if p.width_cm is not None else None,
            "height_cm": str(p.height_cm) if p.height_cm is not None else None,
            "currency": p.currency, "is_active": p.is_active, "is_archived": p.is_archived,
            "archived_at": p.archived_at.isoformat() if p.archived_at else None,
            "images": [{
                "id": str(image.id),
                "object_key": image.object_key,
                "image_url": f"{settings.api_public_base_url.rstrip('/')}/media/{image.object_key}",
                "alt_text": image.alt_text,
                "sort_order": image.sort_order,
                "content_type": image.content_type,
            } for image in sorted(p.images, key=lambda item: item.sort_order)]
        } for p in rows],
        "page": page, "page_size": page_size, "total": total
    }

@router.post("/products", status_code=201, dependencies=[Depends(require_permission("products.write"))])
async def create_product(payload: ProductCreate, db: AsyncSession = Depends(get_db)):
    values = payload.model_dump()
    if values.get("category_id"):
        values["category_id"] = parse_uuid(values["category_id"], "category_id")
        if await db.get(Category, values["category_id"]) is None:
            raise HTTPException(status_code=404, detail="Категория не найдена")
    obj = Product(**values)
    db.add(obj)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Артикул уже используется или нарушено ограничение БД")
    await db.refresh(obj)
    return {"id": str(obj.id), "name": obj.name, "retail_price": str(obj.retail_price), "old_price": str(obj.old_price) if obj.old_price is not None else None, "discount_percent": calculate_discount_percent(obj.old_price, obj.retail_price)}

@router.patch("/products/{product_id}", dependencies=[Depends(require_permission("products.write"))])
async def update_product(product_id: str, payload: ProductUpdate, db: AsyncSession = Depends(get_db)):
    obj = await db.get(Product, parse_uuid(product_id, "product_id"))
    if obj is None or obj.is_archived:
        raise HTTPException(status_code=404, detail="Товар не найден или находится в архиве")
    values = payload.model_dump(exclude_unset=True)
    if values.get("category_id"):
        values["category_id"] = parse_uuid(values["category_id"], "category_id")
        if await db.get(Category, values["category_id"]) is None:
            raise HTTPException(status_code=404, detail="Категория не найдена")
    effective_retail_price = values.get("retail_price", obj.retail_price)
    effective_old_price = values.get("old_price", obj.old_price)
    if effective_old_price is not None and (effective_old_price <= 0 or effective_old_price <= effective_retail_price):
        raise HTTPException(status_code=422, detail="old_price должна быть больше нуля и retail_price")
    for key, value in values.items():
        setattr(obj, key, value)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Артикул уже используется или нарушено ограничение БД")
    await db.refresh(obj)
    return {"id": str(obj.id), "name": obj.name, "retail_price": str(obj.retail_price), "old_price": str(obj.old_price) if obj.old_price is not None else None, "discount_percent": calculate_discount_percent(obj.old_price, obj.retail_price)}

@router.delete("/products/{product_id}", status_code=200, dependencies=[Depends(require_permission("products.write"))])
async def delete_product_permanently(product_id: str, request: Request, actor: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Permanently delete catalog product and dependent catalog/stock records; preserve order snapshots."""
    product = await db.scalar(select(Product).where(Product.id == parse_uuid(product_id, "product_id")).with_for_update())
    if product is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    balances = (await db.execute(select(StockBalance).where(StockBalance.product_id == product.id).with_for_update())).scalars().all()
    active_reservation = await db.scalar(select(StockReservation.id).where(
        StockReservation.product_id == product.id,
        StockReservation.status == "active",
        StockReservation.released_at.is_(None),
    ).limit(1))
    if active_reservation or any(balance.reserved_quantity > 0 for balance in balances):
        raise HTTPException(status_code=409, detail="Нельзя удалить товар: есть активные резервы в заказах")
    images = (await db.execute(select(ProductImage).where(ProductImage.product_id == product.id))).scalars().all()
    # Product id in order_items is SET NULL; name/article/price snapshots remain intact.
    await db.execute(delete(CartItem).where(CartItem.product_id == product.id))
    await db.execute(delete(ProductReview).where(ProductReview.product_id == product.id))
    await db.execute(delete(PurchaseItem).where(PurchaseItem.product_id == product.id))
    await db.execute(delete(StockReservation).where(StockReservation.product_id == product.id))
    await db.execute(delete(StockMovement).where(StockMovement.product_id == product.id))
    await db.execute(delete(StockBalance).where(StockBalance.product_id == product.id))
    await db.execute(delete(ProductImage).where(ProductImage.product_id == product.id))
    db.add(AuditLog(actor_user_id=actor.id, action="product.deleted", entity_type="product", entity_id=product.id,
                    details={"name": product.name, "article": product.article, "deleted_permanently": True}))
    await db.delete(product)
    await db.commit()
    # Best-effort removal of local media after DB commit. Missing files do not undo deletion.
    from pathlib import Path
    root = Path(settings.media_storage_path).resolve()
    for image in images:
        path = (root / image.object_key).resolve()
        if root in path.parents:
            try: path.unlink(missing_ok=True)
            except OSError: pass
    return {"id": str(product_id), "deleted": True}

@router.post("/products/{product_id}/archive", dependencies=[Depends(require_permission("products.write"))])
async def archive_product(product_id: str, db: AsyncSession = Depends(get_db)):
    obj = await db.get(Product, parse_uuid(product_id, "product_id"))
    if obj is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    if not obj.is_archived:
        from datetime import datetime, timezone
        obj.is_archived = True
        obj.is_active = False
        obj.archived_at = datetime.now(timezone.utc)
        # Archived products should no longer remain in any customer cart.
        await db.execute(delete(CartItem).where(CartItem.product_id == obj.id))
        await db.commit()
    return {"id": str(obj.id), "is_archived": obj.is_archived}

@router.post("/products/{product_id}/restore", dependencies=[Depends(require_permission("products.write"))])
async def restore_product(product_id: str, db: AsyncSession = Depends(get_db)):
    """Restore an archived product to the active catalog."""
    obj = await db.get(Product, parse_uuid(product_id, "product_id"))
    if obj is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    if obj.is_archived:
        obj.is_archived = False
        obj.is_active = True
        obj.archived_at = None
        obj.archived_by = None
        await db.commit()
    return {"id": str(obj.id), "is_archived": obj.is_archived, "is_active": obj.is_active}

@router.post("/products/{product_id}/images", status_code=201, dependencies=[Depends(require_permission("products.write"))])
async def upload_product_image(
    product_id: str,
    file: UploadFile = File(...),
    alt_text: str | None = Form(default=None),
    sort_order: int = Form(default=0),
    db: AsyncSession = Depends(get_db),
):
    product = await db.scalar(
        select(Product).where(Product.id == parse_uuid(product_id, "product_id")).with_for_update()
    )
    if product is None or product.is_archived:
        raise HTTPException(status_code=404, detail="Товар не найден")

    media_count = await db.scalar(
        select(func.count(ProductImage.id)).where(ProductImage.product_id == product.id)
    ) or 0
    if media_count >= 10:
        raise HTTPException(status_code=409, detail="К карточке товара можно добавить не более 10 файлов")

    allowed_types = {
        "image/jpeg": (".jpg", lambda data: data.startswith(b"\xff\xd8\xff"), settings.media_max_upload_bytes),
        "image/png": (".png", lambda data: data.startswith(b"\x89PNG\r\n\x1a\n"), settings.media_max_upload_bytes),
        "image/webp": (".webp", lambda data: len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP", settings.media_max_upload_bytes),
        "video/mp4": (".mp4", lambda data: len(data) >= 12 and data[4:8] == b"ftyp", 100 * 1024 * 1024),
        "video/quicktime": (".mov", lambda data: len(data) >= 12 and data[4:8] == b"ftyp", 100 * 1024 * 1024),
        "video/webm": (".webm", lambda data: data.startswith(bytes.fromhex("1a45dfa3")), 100 * 1024 * 1024),
    }
    file_info = allowed_types.get(file.content_type or "")
    if file_info is None:
        raise HTTPException(status_code=415, detail="Поддерживаются JPEG, PNG, WebP, MP4, MOV и WebM")
    extension, signature_check, max_bytes = file_info
    content = await file.read(max_bytes + 1)
    if not content:
        raise HTTPException(status_code=400, detail="Файл пуст")
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail="Изображение превышает 10 МБ или видео превышает 100 МБ")
    if not signature_check(content):
        raise HTTPException(status_code=415, detail="Содержимое файла не соответствует заявленному типу")

    from pathlib import Path
    import os
    import tempfile
    media_root = Path(settings.media_storage_path).resolve()
    relative_key = f"products/{product.id}/{uuid.uuid4().hex}{extension}"
    destination = (media_root / relative_key).resolve()
    if media_root not in destination.parents:
        raise HTTPException(status_code=400, detail="Недопустимый путь файла")
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        fd, temporary_name = tempfile.mkstemp(prefix=".upload-", dir=str(destination.parent))
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary_name, destination)
        finally:
            if os.path.exists(temporary_name):
                os.unlink(temporary_name)
    except OSError as exc:
        raise HTTPException(status_code=503, detail="Не удалось записать файл в постоянное хранилище Amvera. Проверьте /data и права доступа.") from exc

    image = ProductImage(
        product_id=product.id, object_key=relative_key,
        original_filename=(file.filename or "")[:255] or None,
        content_type=file.content_type, size_bytes=len(content),
        alt_text=(alt_text or file.filename or product.name)[:250], sort_order=sort_order,
    )
    db.add(image)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        destination.unlink(missing_ok=True)
        raise HTTPException(status_code=409, detail="Не удалось сохранить изображение товара")
    await db.refresh(image)
    return {"id": str(image.id), "object_key": image.object_key}

@router.patch("/products/{product_id}/images/order", dependencies=[Depends(require_permission("products.write"))])
async def reorder_product_images(
    product_id: str,
    payload: ProductImageOrderRequest,
    db: AsyncSession = Depends(get_db),
):
    product = await db.scalar(
        select(Product).where(Product.id == parse_uuid(product_id, "product_id")).with_for_update()
    )
    if product is None or product.is_archived:
        raise HTTPException(status_code=404, detail="Товар не найден")

    try:
        requested_ids = [uuid.UUID(value) for value in payload.image_ids]
    except ValueError:
        raise HTTPException(status_code=422, detail="Некорректный идентификатор медиафайла")
    if len(set(requested_ids)) != len(requested_ids):
        raise HTTPException(status_code=422, detail="Список медиафайлов содержит повторы")

    images = (await db.execute(
        select(ProductImage).where(ProductImage.product_id == product.id).with_for_update()
    )).scalars().all()
    if len(images) != len(requested_ids) or {image.id for image in images} != set(requested_ids):
        raise HTTPException(status_code=409, detail="Список медиафайлов карточки изменился. Обновите карточку и повторите")

    images_by_id = {image.id: image for image in images}
    for sort_order, image_id in enumerate(requested_ids):
        images_by_id[image_id].sort_order = sort_order
    await db.commit()
    return {"image_ids": [str(image_id) for image_id in requested_ids]}

@router.delete("/products/{product_id}/images/{image_id}", dependencies=[Depends(require_permission("products.write"))])
async def delete_product_image(
    product_id: str,
    image_id: str,
    db: AsyncSession = Depends(get_db),
):
    product = await db.scalar(
        select(Product).where(Product.id == parse_uuid(product_id, "product_id")).with_for_update()
    )
    if product is None:
        raise HTTPException(status_code=404, detail="Товар не найден")
    image = await db.scalar(
        select(ProductImage).where(
            ProductImage.id == parse_uuid(image_id, "image_id"),
            ProductImage.product_id == product.id,
        ).with_for_update()
    )
    if image is None:
        raise HTTPException(status_code=404, detail="Медиафайл не найден в этой карточке")

    object_key = image.object_key
    await db.delete(image)
    remaining = (await db.execute(
        select(ProductImage).where(ProductImage.product_id == product.id)
        .order_by(ProductImage.sort_order, ProductImage.created_at, ProductImage.id)
        .with_for_update()
    )).scalars().all()
    for sort_order, remaining_image in enumerate(remaining):
        remaining_image.sort_order = sort_order
    await db.commit()

    from pathlib import Path
    root = Path(settings.media_storage_path).resolve()
    path = (root / object_key).resolve()
    if root in path.parents:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    return {"id": image_id, "deleted": True}

@router.get("/warehouses", dependencies=[Depends(require_permission("warehouse.read"))])
async def list_warehouses(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(Warehouse).order_by(Warehouse.name))).scalars().all()
    return [{"id": str(w.id), "name": w.name, "code": w.code, "is_active": w.is_active} for w in rows]

@router.get("/stock", dependencies=[Depends(require_permission("warehouse.read"))])
async def list_stock(
    warehouse_id: str | None = None,
    db: AsyncSession = Depends(get_db)
):
    query = select(StockBalance, Product, Warehouse).join(Product, Product.id == StockBalance.product_id).join(Warehouse, Warehouse.id == StockBalance.warehouse_id)
    if warehouse_id:
        query = query.where(StockBalance.warehouse_id == parse_uuid(warehouse_id, "warehouse_id"))
    rows = (await db.execute(query.order_by(Product.name))).all()
    return [{
        "warehouse_id": str(b.warehouse_id), "warehouse": w.name,
        "product_id": str(p.id), "product": p.name,
        "quantity": b.quantity, "reserved_quantity": b.reserved_quantity,
        "available_quantity": b.quantity - b.reserved_quantity
    } for b, p, w in rows]

@router.post("/stock/adjust", dependencies=[Depends(require_permission("warehouse.write"))])
async def adjust_stock(payload: StockAdjustmentRequest, request: Request, actor: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    warehouse_id = parse_uuid(payload.warehouse_id, "warehouse_id")
    product_id = parse_uuid(payload.product_id, "product_id")
    if await db.get(Warehouse, warehouse_id) is None or await db.get(Product, product_id) is None:
        raise HTTPException(status_code=404, detail="Склад или товар не найден")
    balance = await db.scalar(
        select(StockBalance).where(
            StockBalance.warehouse_id == warehouse_id,
            StockBalance.product_id == product_id
        ).with_for_update()
    )
    if balance is None:
        if payload.quantity_delta < 0:
            raise HTTPException(status_code=409, detail="Недостаточно остатка")
        balance = StockBalance(warehouse_id=warehouse_id, product_id=product_id, quantity=0, reserved_quantity=0)
        db.add(balance)
        await db.flush()
    new_quantity = balance.quantity + payload.quantity_delta
    if new_quantity < balance.reserved_quantity:
        raise HTTPException(status_code=409, detail="Нельзя уменьшить остаток ниже зарезервированного количества")
    if new_quantity < 0:
        raise HTTPException(status_code=409, detail="Остаток не может быть отрицательным")
    balance.quantity = new_quantity
    db.add(StockMovement(
        warehouse_id=warehouse_id, product_id=product_id,
        movement_type="manual_adjustment", quantity_delta=payload.quantity_delta,
        comment=payload.comment
    ))
    db.add(AuditLog(actor_user_id=actor.id, action="stock.adjusted", entity_type="stock_balance",
                    entity_id=balance.id, details={"warehouse_id": str(warehouse_id), "product_id": str(product_id),
                    "quantity_delta": payload.quantity_delta, "new_quantity": new_quantity, "comment": payload.comment},
                    ip_address=request.client.host if request.client else None))
    await db.commit()
    return {
        "warehouse_id": str(warehouse_id), "product_id": str(product_id),
        "quantity": balance.quantity, "reserved_quantity": balance.reserved_quantity,
        "available_quantity": balance.quantity - balance.reserved_quantity
    }

@router.get("/stock/movements", dependencies=[Depends(require_permission("warehouse.read"))])
async def list_stock_movements(
    warehouse_id: str | None = None,
    product_id: str | None = None,
    limit: int = Query(default=100, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    query = (
        select(StockMovement, Product, Warehouse)
        .join(Product, Product.id == StockMovement.product_id)
        .join(Warehouse, Warehouse.id == StockMovement.warehouse_id)
    )
    if warehouse_id:
        query = query.where(StockMovement.warehouse_id == parse_uuid(warehouse_id, "warehouse_id"))
    if product_id:
        query = query.where(StockMovement.product_id == parse_uuid(product_id, "product_id"))
    rows = (await db.execute(query.order_by(StockMovement.created_at.desc()).limit(limit))).all()
    return [{
        "id": str(m.id), "warehouse_id": str(m.warehouse_id), "warehouse": w.name,
        "product_id": str(m.product_id), "product": p.name,
        "movement_type": m.movement_type, "quantity_delta": m.quantity_delta,
        "comment": m.comment, "created_at": m.created_at.isoformat() if m.created_at else None,
    } for m, p, w in rows]

@router.get("/staff", dependencies=[Depends(require_permission("staff.read"))])
async def list_staff(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(StaffAccount, User).join(User, User.id == StaffAccount.user_id)
        .order_by(StaffAccount.created_at.desc())
    )).all()
    result = []
    for staff, user in rows:
        roles = (await db.execute(
            select(Role.name).join(StaffRole, StaffRole.role_id == Role.id)
            .where(StaffRole.staff_id == staff.id).order_by(Role.name)
        )).scalars().all()
        result.append({
            "staff_id": str(staff.id), "user_id": str(user.id), "email": user.email,
            "phone": user.phone, "is_active": staff.is_active and user.is_active,
            "two_factor_enabled": staff.two_factor_enabled, "roles": roles,
            "created_at": staff.created_at.isoformat() if staff.created_at else None,
        })
    return result


@router.get("/staff/roles", dependencies=[Depends(require_permission("staff.read"))])
async def list_staff_roles(db: AsyncSession = Depends(get_db)):
    roles = (await db.execute(select(Role).order_by(Role.name))).scalars().all()
    result = []
    for role in roles:
        permissions = (await db.execute(
            select(Permission.code, Permission.description)
            .join(RolePermission, RolePermission.permission_id == Permission.id)
            .where(RolePermission.role_id == role.id).order_by(Permission.code)
        )).all()
        result.append({
            "name": role.name, "description": role.description,
            "permissions": [{"code": code, "description": description} for code, description in permissions],
        })
    return result


async def _actor_is_owner(db: AsyncSession, actor: User) -> bool:
    return bool(await db.scalar(
        select(StaffRole.id).join(StaffAccount, StaffAccount.id == StaffRole.staff_id)
        .join(Role, Role.id == StaffRole.role_id)
        .where(StaffAccount.user_id == actor.id, StaffAccount.is_active.is_(True), Role.name == "owner")
    ))


async def _active_owner_count(db: AsyncSession) -> int:
    return int(await db.scalar(
        select(func.count(func.distinct(StaffAccount.id)))
        .join(StaffRole, StaffRole.staff_id == StaffAccount.id)
        .join(Role, Role.id == StaffRole.role_id)
        .join(User, User.id == StaffAccount.user_id)
        .where(StaffAccount.is_active.is_(True), User.is_active.is_(True), Role.name == "owner")
    ) or 0)


@router.post("/staff", status_code=201, dependencies=[Depends(require_permission("staff.write"))])
async def create_staff(
    payload: StaffCreateRequest, actor: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    email = (payload.email.lower().strip() or None) if payload.email else None
    phone = (payload.phone.strip() or None) if payload.phone else None
    if not email and not phone:
        raise HTTPException(status_code=422, detail="Нужен email или телефон")
    if len(set(payload.role_names)) != len(payload.role_names):
        raise HTTPException(status_code=422, detail="Роли не должны повторяться")
    roles = (await db.execute(select(Role).where(Role.name.in_(payload.role_names)))).scalars().all()
    if len(roles) != len(set(payload.role_names)):
        raise HTTPException(status_code=422, detail="Одна или несколько ролей не существуют")
    if any(role.name == "owner" for role in roles) and not await _actor_is_owner(db, actor):
        raise HTTPException(status_code=403, detail="Назначать роль владельца может только действующий владелец")
    user = User(email=email, phone=phone, password_hash=hash_password(payload.password), is_active=True)
    db.add(user)
    try:
        await db.flush()
        staff = StaffAccount(user_id=user.id, is_active=True, two_factor_enabled=False)
        db.add(staff)
        await db.flush()
        for role in roles:
            db.add(StaffRole(staff_id=staff.id, role_id=role.id))
        db.add(AuditLog(
            actor_user_id=actor.id, action="staff.created", entity_type="staff", entity_id=staff.id,
            details={"roles": sorted(r.name for r in roles)},
        ))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Пользователь с таким email или телефоном уже существует")
    return {"staff_id": str(staff.id), "user_id": str(user.id), "roles": [r.name for r in roles]}


@router.put("/staff/{staff_id}/roles", dependencies=[Depends(require_permission("staff.write"))])
async def update_staff_roles(
    staff_id: str, payload: StaffRoleUpdateRequest,
    actor: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    staff = await db.scalar(select(StaffAccount).where(
        StaffAccount.id == parse_uuid(staff_id, "staff_id")
    ).with_for_update())
    if staff is None:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    if len(set(payload.role_names)) != len(payload.role_names):
        raise HTTPException(status_code=422, detail="Роли не должны повторяться")
    roles = (await db.execute(select(Role).where(Role.name.in_(payload.role_names)))).scalars().all()
    if len(roles) != len(set(payload.role_names)):
        raise HTTPException(status_code=422, detail="Одна или несколько ролей не существуют")
    actor_is_owner = await _actor_is_owner(db, actor)
    # Lock the owner role row to serialize concurrent changes to the last owner.
    owner_role = await db.scalar(select(Role).where(Role.name == "owner").with_for_update())
    current = (await db.execute(select(StaffRole).where(StaffRole.staff_id == staff.id))).scalars().all()
    old_role_ids = {link.role_id for link in current}
    target_is_owner = bool(owner_role and owner_role.id in old_role_ids)
    if (target_is_owner or any(role.name == "owner" for role in roles)) and not actor_is_owner:
        raise HTTPException(status_code=403, detail="Управлять учётной записью владельца может только действующий владелец")
    new_role_ids = {role.id for role in roles}
    if owner_role and owner_role.id in old_role_ids and owner_role.id not in new_role_ids and staff.is_active:
        user = await db.get(User, staff.user_id)
        if user and user.is_active and await _active_owner_count(db) <= 1:
            raise HTTPException(status_code=409, detail="Нельзя снять роль последнего активного владельца")
    old_names = (await db.execute(select(Role.name).where(Role.id.in_(old_role_ids)))).scalars().all() if old_role_ids else []
    for link in current:
        await db.delete(link)
    for role in roles:
        db.add(StaffRole(staff_id=staff.id, role_id=role.id))
    db.add(AuditLog(
        actor_user_id=actor.id, action="staff.roles_updated", entity_type="staff", entity_id=staff.id,
        details={"old_roles": sorted(old_names), "new_roles": sorted(r.name for r in roles)},
    ))
    await db.commit()
    return {"staff_id": str(staff.id), "roles": [r.name for r in roles]}


@router.patch("/staff/{staff_id}/status", dependencies=[Depends(require_permission("staff.write"))])
async def update_staff_status(
    staff_id: str, payload: StaffStatusUpdateRequest,
    actor: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    staff = await db.scalar(select(StaffAccount).where(
        StaffAccount.id == parse_uuid(staff_id, "staff_id")
    ).with_for_update())
    if staff is None:
        raise HTTPException(status_code=404, detail="Сотрудник не найден")
    user = await db.scalar(select(User).where(User.id == staff.user_id).with_for_update())
    if user is None:
        raise HTTPException(status_code=404, detail="Учётная запись сотрудника не найдена")
    if actor.id == user.id and not payload.is_active:
        raise HTTPException(status_code=409, detail="Нельзя заблокировать собственную учётную запись")
    if not payload.is_active and staff.is_active and user.is_active:
        owner_role = await db.scalar(select(Role).where(Role.name == "owner").with_for_update())
        if owner_role:
            is_owner = await db.scalar(select(StaffRole.id).where(
                StaffRole.staff_id == staff.id, StaffRole.role_id == owner_role.id
            ))
            if is_owner and not await _actor_is_owner(db, actor):
                raise HTTPException(status_code=403, detail="Блокировать учётную запись владельца может только другой действующий владелец")
            if is_owner and await _active_owner_count(db) <= 1:
                raise HTTPException(status_code=409, detail="Нельзя заблокировать последнего активного владельца")
    previous = staff.is_active and user.is_active
    staff.is_active = payload.is_active
    user.is_active = payload.is_active
    if not payload.is_active:
        now = datetime.now(timezone.utc)
        sessions = (await db.execute(select(RefreshSession).where(
            RefreshSession.user_id == user.id, RefreshSession.revoked_at.is_(None)
        ).with_for_update())).scalars().all()
        for session in sessions:
            session.revoked_at = now
    db.add(AuditLog(
        actor_user_id=actor.id, action="staff.status_changed", entity_type="staff", entity_id=staff.id,
        details={"old_is_active": previous, "new_is_active": payload.is_active},
    ))
    await db.commit()
    return {"staff_id": str(staff.id), "is_active": payload.is_active}


@router.get("/reviews", dependencies=[Depends(require_permission("reviews.moderate"))])
async def list_reviews(status: str = Query(default="pending", pattern="^(pending|published|rejected|all)$"),
                       page: int = Query(default=1, ge=1), page_size: int = Query(default=30, ge=1, le=100),
                       db: AsyncSession = Depends(get_db)):
    conditions = [] if status == "all" else [ProductReview.moderation_status == status]
    total = await db.scalar(select(func.count(ProductReview.id)).where(*conditions)) or 0
    rows = (await db.execute(select(ProductReview, Product.name, User.email, User.phone)
        .join(Product, Product.id == ProductReview.product_id)
        .join(User, User.id == ProductReview.user_id)
        .where(*conditions).order_by(ProductReview.created_at.desc())
        .offset((page-1)*page_size).limit(page_size))).all()
    items = []
    for r, name, email, phone in rows:
        admin_media = []
        for media in (r.media or []):
            key = str(media.get("url", "")).split("/media/", 1)[-1]
            expires = int(time.time()) + 600
            signature = hmac.new(settings.jwt_secret_key.encode("utf-8"), f"{key}:{expires}".encode("utf-8"), hashlib.sha256).hexdigest()
            admin_media.append({**media, "url": f"{settings.api_public_base_url.rstrip('/')}/media/{key}?expires={expires}&sig={signature}"})
        items.append({"id":str(r.id),"product_id":str(r.product_id),"product_name":name,
            "order_id":str(r.order_id),"author":email or phone or "Покупатель", "rating":r.rating,
            "text":r.text,"media":admin_media,"publication_consent":r.publication_consent or {},
            "public_display_name":r.public_display_name,"status":r.moderation_status,
            "moderation_note":r.moderation_note,"created_at":r.created_at.isoformat()})
    return {"items":items,"page":page,"page_size":page_size,"total":int(total)}

@router.patch("/reviews/{review_id}", dependencies=[Depends(require_permission("reviews.moderate"))])
async def moderate_review(review_id: str, payload: dict, request: Request,
                          actor: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    review = await db.get(ProductReview, parse_uuid(review_id, "review_id"))
    if review is None: raise HTTPException(status_code=404, detail="Отзыв не найден")
    status_value = payload.get("status")
    if status_value not in {"published", "rejected", "pending"}:
        raise HTTPException(status_code=422, detail="Недопустимый статус модерации")
    note = str(payload.get("note") or "").strip()[:500] or None
    from datetime import datetime, timezone
    review.moderation_status = status_value
    review.moderation_note = note
    review.moderated_by = actor.id
    review.moderated_at = datetime.now(timezone.utc)
    db.add(AuditLog(actor_user_id=actor.id, action="review.moderated", entity_type="product_review",
        entity_id=review.id, details={"status":status_value,"note":note},
        ip_address=request.client.host if request.client else None))
    await db.commit()
    return {"id":str(review.id),"status":review.moderation_status}
