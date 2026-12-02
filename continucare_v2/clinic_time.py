"""Civil dates for the clinic's Asia/Shanghai service area."""

from datetime import date, datetime
from zoneinfo import ZoneInfo

SHANGHAI = ZoneInfo("Asia/Shanghai")


def local_day() -> date:
    return datetime.now(SHANGHAI).date()
