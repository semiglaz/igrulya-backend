"""Limits for customer supplied review media stored on the persistent volume."""
import logging
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import ReviewMediaUpload

MAX_FILES_PER_REVIEW = 5
MAX_FILES_PER_USER_PER_24H = 10
MAX_BYTES_PER_USER_PER_24H = 100 * 1024 * 1024
UNCLAIMED_UPLOAD_TTL = timedelta(hours=24)
_log = logging.getLogger(__name__)


def review_media_quota_allows(
    *,
    files_last_24h: int,
    bytes_last_24h: int,
    files_for_order_product: int,
    incoming_bytes: int,
) -> bool:
    return (
        files_last_24h + 1 <= MAX_FILES_PER_USER_PER_24H
        and bytes_last_24h + incoming_bytes <= MAX_BYTES_PER_USER_PER_24H
        and files_for_order_product < MAX_FILES_PER_REVIEW
    )


async def delete_expired_unclaimed_review_media(
    db: AsyncSession,
    storage_path: str,
    *,
    now: datetime | None = None,
) -> int:
    """Remove unattached uploads after 24 hours and release their quota rows."""
    current_time = now or datetime.now(timezone.utc)
    cutoff = current_time - UNCLAIMED_UPLOAD_TTL
    rows = (await db.execute(
        select(ReviewMediaUpload)
        .where(
            ReviewMediaUpload.review_id.is_(None),
            ReviewMediaUpload.created_at < cutoff,
        )
        .order_by(ReviewMediaUpload.created_at)
        .limit(500)
        .with_for_update(skip_locked=True)
    )).scalars().all()
    root = Path(storage_path).resolve()
    removed = 0
    for row in rows:
        target = (root / row.object_key).resolve()
        if root not in target.parents:
            _log.error("Ignoring review media key outside configured storage root")
            continue
        try:
            target.unlink(missing_ok=True)
        except OSError:
            _log.warning("Could not remove expired unclaimed review media file")
            continue
        await db.delete(row)
        removed += 1
    await db.commit()
    return removed
