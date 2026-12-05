from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo
from fastapi import HTTPException

STORE_TZ = ZoneInfo("Asia/Yekaterinburg")


def audit_period_bounds(date_from: date | None, date_to: date | None):
    if date_from and date_to and date_from > date_to:
        raise HTTPException(status_code=422, detail="Начальная дата не может быть позже конечной")
    start = datetime.combine(date_from, time.min, tzinfo=STORE_TZ).astimezone(timezone.utc) if date_from else None
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=STORE_TZ).astimezone(timezone.utc) if date_to else None
    return start, end
