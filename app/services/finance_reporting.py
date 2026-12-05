from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo
from fastapi import HTTPException

STORE_TZ = ZoneInfo("Asia/Yekaterinburg")


def finance_period_bounds(date_from: date, date_to: date) -> tuple[datetime, datetime]:
    if date_from > date_to:
        raise HTTPException(status_code=422, detail="date_from не может быть позже date_to")
    start = datetime.combine(date_from, time.min, tzinfo=STORE_TZ)
    end = datetime.combine(date_to + timedelta(days=1), time.min, tzinfo=STORE_TZ)
    return start, end
