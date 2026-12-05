from datetime import date
from io import BytesIO
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import StreamingResponse
from sqlalchemy import String, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_deps import require_permission
from app.db import get_db
from app.models.entities import AuditLog, User, StaffAccount
from app.services.audit_period import STORE_TZ, audit_period_bounds

router = APIRouter(prefix="/admin/audit", tags=["admin-audit"])


def _query(q: str | None, action: str | None, entity_type: str | None,
           actor_user_id: str | None, date_from: date | None, date_to: date | None):
    stmt = select(AuditLog, User).outerjoin(User, User.id == AuditLog.actor_user_id)
    if q and q.strip():
        needle = f"%{q.strip()}%"
        stmt = stmt.where(or_(AuditLog.action.ilike(needle), AuditLog.entity_type.ilike(needle),
                              cast(AuditLog.entity_id, String).ilike(needle),
                              cast(AuditLog.details, String).ilike(needle),
                              User.email.ilike(needle), User.phone.ilike(needle)))
    if action:
        stmt = stmt.where(AuditLog.action == action)
    if entity_type:
        stmt = stmt.where(AuditLog.entity_type == entity_type)
    if actor_user_id:
        try:
            actor_id = UUID(actor_user_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="Некорректный идентификатор сотрудника")
        stmt = stmt.where(AuditLog.actor_user_id == actor_id)
    start, end = audit_period_bounds(date_from, date_to)
    if start:
        stmt = stmt.where(AuditLog.created_at >= start)
    if end:
        stmt = stmt.where(AuditLog.created_at < end)
    return stmt


def _serialize(log: AuditLog, user: User | None):
    return {
        "id": str(log.id), "actor_user_id": str(log.actor_user_id) if log.actor_user_id else None,
        "actor_email": user.email if user else None, "actor_phone": user.phone if user else None,
        "action": log.action, "entity_type": log.entity_type,
        "entity_id": str(log.entity_id) if log.entity_id else None,
        "details": log.details or {}, "ip_address": log.ip_address,
        "created_at": log.created_at.isoformat() if log.created_at else None,
    }


@router.get("", dependencies=[Depends(require_permission("audit.read"))])
async def list_audit_logs(
    q: str | None = Query(default=None, max_length=160),
    action: str | None = Query(default=None, max_length=100),
    entity_type: str | None = Query(default=None, max_length=100),
    actor_user_id: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    stmt = _query(q, action, entity_type, actor_user_id, date_from, date_to)
    count_stmt = select(func.count()).select_from(stmt.order_by(None).subquery())
    total = int(await db.scalar(count_stmt) or 0)
    rows = (await db.execute(stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc())
                             .offset((page - 1) * page_size).limit(page_size))).all()
    return {"items": [_serialize(log, user) for log, user in rows],
            "page": page, "page_size": page_size, "total": total}


@router.get("/actors", dependencies=[Depends(require_permission("audit.read"))])
async def list_audit_actors(db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(
        select(User.id, User.email, User.phone, func.count(AuditLog.id).label("events_count"))
        .join(AuditLog, AuditLog.actor_user_id == User.id)
        .join(StaffAccount, StaffAccount.user_id == User.id)
        .group_by(User.id, User.email, User.phone)
        .order_by(User.email, User.phone)
    )).all()
    return [{"user_id": str(user_id), "email": email, "phone": phone, "events_count": count}
            for user_id, email, phone, count in rows]


@router.get("/export.xlsx", dependencies=[Depends(require_permission("audit.read"))])
async def export_audit_logs(
    q: str | None = Query(default=None, max_length=160),
    action: str | None = Query(default=None, max_length=100),
    entity_type: str | None = Query(default=None, max_length=100),
    actor_user_id: str | None = None,
    date_from: date | None = None,
    date_to: date | None = None,
    db: AsyncSession = Depends(get_db),
):
    stmt = _query(q, action, entity_type, actor_user_id, date_from, date_to)
    rows = (await db.execute(stmt.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(20000))).all()
    try:
        from openpyxl import Workbook
        from openpyxl.styles import Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:
        raise HTTPException(status_code=503, detail="Для экспорта XLSX установите зависимость openpyxl")
    wb = Workbook()
    ws = wb.active
    ws.title = "Журнал аудита"
    ws.append(["Дата и время (Екатеринбург)", "Сотрудник", "Телефон", "Действие", "Тип объекта", "ID объекта", "IP", "Подробности"])
    for log, user in rows:
        local_time = log.created_at.astimezone(STORE_TZ).replace(tzinfo=None) if log.created_at else None
        ws.append([local_time, user.email if user else None, user.phone if user else None,
                   log.action, log.entity_type, str(log.entity_id) if log.entity_id else None,
                   log.ip_address, str(log.details or {})])
    for cell in ws[1]:
        cell.font = Font(bold=True, color="FFFFFF")
        cell.fill = PatternFill("solid", fgColor="263B59")
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions
    for idx, width in enumerate([24, 32, 20, 28, 18, 38, 18, 70], 1):
        ws.column_dimensions[get_column_letter(idx)].width = width
    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)
    filename = "igrulya-audit-log.xlsx"
    return StreamingResponse(buffer, media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                             headers={"Content-Disposition": f'attachment; filename="{filename}"'})
