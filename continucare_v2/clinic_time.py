"""Civil dates for the clinic's Asia/Shanghai service area."""

from datetime import UTC, date, datetime
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def clinic_date(instant: datetime) -> date:
    return instant.astimezone(SHANGHAI).date()


def local_day() -> date:
    return clinic_date(datetime.now(UTC))
