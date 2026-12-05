"""Retry pending/failed automatic carrier registrations.

Run from the backend project root as a scheduled job (for example, once per minute).
The first attempt is made immediately after YooKassa confirms payment; this worker
handles transient outages and application restarts without creating duplicate orders.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db import SessionLocal
from app.models.entities import Shipment
from app.services.carrier_dispatch import dispatch_paid_order

RETRY_DELAYS_SECONDS = {
    1: 60,
    2: 5 * 60,
    3: 15 * 60,
    4: 30 * 60,
}


async def main() -> None:
    now = datetime.now(timezone.utc)
    async with SessionLocal() as db:
        shipments = (await db.execute(
            select(Shipment).where(
                Shipment.provider.in_(["ozon", "cdek", "5post", "fivepost"]),
                Shipment.auto_dispatch_status.in_(["pending", "failed", "processing"]),
                Shipment.auto_dispatch_attempts <= 5,
            ).order_by(Shipment.auto_dispatch_updated_at.asc().nullsfirst())
        )).scalars().all()
        candidates: list[tuple[str, str, int, datetime | None, str]] = []
        for shipment in shipments:
            updated = shipment.auto_dispatch_updated_at
            if updated is not None and updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
            status = shipment.auto_dispatch_status
            attempts = int(shipment.auto_dispatch_attempts or 0)
            if status == "processing":
                # Recover a process that crashed after recording the fifth attempt.
                delay = 10 * 60
            elif status == "failed":
                if attempts >= 5:
                    continue
                delay = RETRY_DELAYS_SECONDS.get(attempts, 30 * 60)
            else:
                delay = 60
            if updated is not None and now - updated < timedelta(seconds=delay):
                continue
            candidates.append((str(shipment.order_id), status, attempts, updated, shipment.provider))

    processed = 0
    for order_id, _status, _attempts, _updated, _provider in candidates:
        async with SessionLocal() as db:
            result = await dispatch_paid_order(db, order_id)
            if result is not None:
                processed += 1
                print(f"carrier dispatch order={order_id} result={result.get('status')}")
    print(f"carrier dispatch worker: checked={len(candidates)} processed={processed}")


if __name__ == "__main__":
    asyncio.run(main())
