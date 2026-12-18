from fastapi import Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from app.db import get_db
from app.models.entities import User, StaffAccount, StaffRole, Role, RolePermission, Permission
from app.api.deps import get_current_user

async def get_current_staff(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> StaffAccount:
    result = await db.execute(
        select(StaffAccount).where(
            StaffAccount.user_id == user.id,
            StaffAccount.is_active.is_(True),
        )
    )
    staff = result.scalar_one_or_none()
    if staff is None:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Доступ только для сотрудников")
    privileged_role = await db.scalar(
        select(Role.id)
        .join(StaffRole, StaffRole.role_id == Role.id)
        .where(StaffRole.staff_id == staff.id, Role.name.in_(("owner", "administrator")))
        .limit(1)
    )
    if privileged_role is not None and not getattr(user, "_mfa_authenticated", False):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Для доступа владельца и администратора требуется MFA",
        )
    return staff

async def staff_has_permission(
    db: AsyncSession, staff_id, permission_code: str
) -> bool:
    result = await db.execute(
        select(Permission.id)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .join(Role, Role.id == RolePermission.role_id)
        .join(StaffRole, StaffRole.role_id == Role.id)
        .where(
            StaffRole.staff_id == staff_id,
            Permission.code == permission_code,
        )
        .limit(1)
    )
    return result.scalar_one_or_none() is not None


def require_permission(permission_code: str):
    async def checker(
        staff: StaffAccount = Depends(get_current_staff),
        db: AsyncSession = Depends(get_db),
    ) -> StaffAccount:
        if not await staff_has_permission(db, staff.id, permission_code):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Недостаточно прав: {permission_code}",
            )
        return staff
    return checker
