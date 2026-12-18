import hmac
import json
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.admin_deps import require_permission
from app.core.config import settings
from app.db import get_db
from app.models.support import SupportTicket
from app.services.max_support import allowed_operators, parse_update, process, ticket_number

router = APIRouter(tags=["MAX support"])
MAX_UPDATE_BYTES = 64 * 1024


@router.post("/support/max/webhook", include_in_schema=False)
async def max_webhook(
    request: Request,
    secret: str | None = Header(default=None, alias="X-Max-Bot-Api-Secret"),
    db: AsyncSession = Depends(get_db),
):
    expected = settings.max_support_webhook_secret
    if not settings.max_support_bot_token or len(expected or "") < 24:
        raise HTTPException(404)
    if secret is None or not hmac.compare_digest(secret.encode(), expected.encode()):
        raise HTTPException(403)
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_UPDATE_BYTES:
            raise HTTPException(413)
        body.extend(chunk)
    try:
        update = json.loads(body)
    except (ValueError, RecursionError):
        raise HTTPException(400) from None
    incoming = parse_update(update)
    if incoming is not None:
        async with db.begin():
            await process(db, incoming, allowed_operators(settings.max_support_operator_ids))
    return {"ok": True}


class TicketRow(BaseModel):
    id: int
    number: str
    created_at: datetime
    first_message: str
    status: str


class TicketPage(BaseModel):
    items: list[TicketRow]
    next_before_id: int | None


@router.get(
    "/admin/support/tickets", response_model=TicketPage,
    dependencies=[Depends(require_permission("support.read"))],
)
async def list_tickets(
    before_id: int | None = Query(default=None, ge=1, le=2**63 - 1),
    db: AsyncSession = Depends(get_db),
):
    query = select(SupportTicket).order_by(SupportTicket.id.desc()).limit(51)
    if before_id is not None:
        query = query.where(SupportTicket.id < before_id)
    rows = (await db.scalars(query)).all()
    return TicketPage(
        items=[TicketRow(id=t.id, number=ticket_number(t.id), created_at=t.created_at,
                         first_message=t.first_message, status=t.status) for t in rows[:50]],
        next_before_id=rows[49].id if len(rows) > 50 else None,
    )
