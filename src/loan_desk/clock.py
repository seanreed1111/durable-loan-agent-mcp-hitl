"""The system clock, and how times are shown to people."""

import datetime as dt
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")


class SystemClock:
    def now(self) -> dt.datetime:
        return dt.datetime.now(dt.UTC)


def show_time(moment: dt.datetime) -> str:
    """US Eastern time. This project labels it EST all year."""
    local = moment.astimezone(EASTERN)
    return f"{local:%Y-%m-%d} {local.hour % 12 or 12}:{local:%M %p} EST"
