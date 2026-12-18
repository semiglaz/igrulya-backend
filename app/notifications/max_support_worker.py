import asyncio
import logging
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy import select

from app.core.config import settings
from app.db import SessionLocal
from app.models.support import MaxSupportDelivery
from app.services.max_support import allowed_operators

log = logging.getLogger("igrulya.max_support")
URL = "https://platform-api2.max.ru/messages"


async def deliver_one(client: httpx.AsyncClient) -> bool:
    async with SessionLocal.begin() as db:
        item = await db.scalar(
            select(MaxSupportDelivery).where(MaxSupportDelivery.body.is_not(None),
                                             MaxSupportDelivery.next_attempt_at <= datetime.now(timezone.utc))
            .order_by(MaxSupportDelivery.next_attempt_at, MaxSupportDelivery.id)
            .limit(1).with_for_update(skip_locked=True)
        )
        if item is None:
            return False
        if item.operator_only and item.user_id not in allowed_operators(settings.max_support_operator_ids):
            item.body = None
            return True
        item.attempts += 1
        status = 0
        try:
            response = await client.post(URL, params={"user_id": item.user_id},
                                         headers={"Authorization": settings.max_support_bot_token},
                                         json={"text": item.body})
            status = response.status_code
        except httpx.RequestError:
            pass
        if 200 <= status < 300:
            item.body = None
        elif status in (400, 403, 404) or item.attempts >= 10:
            log.warning("MAX delivery abandoned id=%d status=%d", item.id, status)
            item.body = None
        else:
            delay = min(3600, 5 * 2 ** (item.attempts - 1))
            if status == 429:
                try:
                    delay = max(delay, min(3600, int(response.headers.get("Retry-After", "0"))))
                except ValueError:
                    pass
            item.next_attempt_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
            log.warning("MAX delivery pending retry id=%d status=%d attempt=%d", item.id, status, item.attempts)
        return True


async def run_forever() -> None:
    async with httpx.AsyncClient(timeout=8, follow_redirects=False) as client:
        while True:
            try:
                busy = await deliver_one(client)
            except Exception:
                # Avoid logging exception bodies or parameterized SQL with customer content.
                log.error("MAX support delivery worker failed; retrying shortly")
                await asyncio.sleep(5)
                continue
            await asyncio.sleep(0.10 if busy else 1)
