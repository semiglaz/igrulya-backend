from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models.entities import Permission, Role, RolePermission, StaffAccount, StaffRole, User
from app.core.security import hash_password

PERMISSIONS = {
    "support.read": "Просмотр зарегистрированных обращений MAX",
    "dashboard.read": "Просмотр панели CRM",
    "products.read": "Просмотр товаров в CRM",
    "products.write": "Создание и изменение товаров",
    "products.archive": "Архивирование и восстановление товаров",
    "loyalty.read": "Просмотр бонусов и рефералов",
    "loyalty.write": "Изменение ставок и начисление бонусов",
    "categories.write": "Создание и изменение категорий",
    "warehouse.read": "Просмотр складских остатков",
    "warehouse.write": "Изменение складских остатков",
    "staff.read": "Просмотр сотрудников",
    "staff.write": "Управление сотрудниками и ролями",
    "refunds.read": "Просмотр возвратов",
    "refunds.create": "Создание возвратов покупателям",
    "fiscal.read": "Просмотр фискальных чеков",
    "orders.read": "Просмотр заказов покупателей",
    "orders.write": "Изменение разрешённых статусов заказов",
    "orders.cancel_any": "Отмена заказа при любом статусе (только владелец и администратор)",
    "orders.fulfill": "Подтверждение передачи заказа покупателю",
    "reviews.moderate": "Модерация отзывов покупателей",
    "customers.read": "Просмотр персональных данных покупателей",
    "customers.write": "Редактирование данных покупателей",
    "customers.delete": "Удаление и обезличивание аккаунтов покупателей",
    "finance.read": "Просмотр финансовой отчётности и выгрузок",
    "audit.read": "Просмотр журнала аудита и действий сотрудников",
}

ROLE_PERMISSIONS = {
    "owner": list(PERMISSIONS.keys()),
    "administrator": list(PERMISSIONS.keys()),
    "manager": ["dashboard.read", "products.read", "products.write", "products.archive", "loyalty.read", "loyalty.write", "categories.write", "warehouse.read", "orders.read", "orders.write", "orders.fulfill", "fiscal.read"],
    "storekeeper": ["dashboard.read", "products.read", "warehouse.read", "warehouse.write", "orders.read", "orders.fulfill", "fiscal.read"],
    "accountant": ["dashboard.read", "refunds.read", "refunds.create", "fiscal.read", "finance.read"],
    "marketer": ["dashboard.read", "products.read"],
}

async def seed_rbac(db: AsyncSession) -> None:
    permission_objects = {}
    for code, description in PERMISSIONS.items():
        permission = await db.scalar(select(Permission).where(Permission.code == code))
        if permission is None:
            permission = Permission(code=code, description=description)
            db.add(permission)
            await db.flush()
        permission_objects[code] = permission

    for role_name, codes in ROLE_PERMISSIONS.items():
        role = await db.scalar(select(Role).where(Role.name == role_name))
        if role is None:
            role = Role(name=role_name, description=f"Системная роль: {role_name}")
            db.add(role)
            await db.flush()
        for code in codes:
            permission = permission_objects[code]
            link = await db.scalar(
                select(RolePermission).where(
                    RolePermission.role_id == role.id,
                    RolePermission.permission_id == permission.id,
                )
            )
            if link is None:
                db.add(RolePermission(role_id=role.id, permission_id=permission.id))
    await db.commit()

async def create_initial_owner(
    db: AsyncSession, email: str, password: str, phone: str | None = None
) -> None:
    await seed_rbac(db)
    user = await db.scalar(select(User).where(User.email == email.lower()))
    if user is None:
        user = User(email=email.lower(), phone=phone, password_hash=hash_password(password), is_active=True)
        db.add(user)
        await db.flush()
    staff = await db.scalar(select(StaffAccount).where(StaffAccount.user_id == user.id))
    if staff is None:
        staff = StaffAccount(user_id=user.id, is_active=True, two_factor_enabled=False)
        db.add(staff)
        await db.flush()
    owner = await db.scalar(select(Role).where(Role.name == "owner"))
    assigned = await db.scalar(
        select(StaffRole).where(StaffRole.staff_id == staff.id, StaffRole.role_id == owner.id)
    )
    if assigned is None:
        db.add(StaffRole(staff_id=staff.id, role_id=owner.id))
    await db.commit()
