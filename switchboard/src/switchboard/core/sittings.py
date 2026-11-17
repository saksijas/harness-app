"""The crew protocol's sittings and quiet hours, in New York time (088 T7).

Sittings are 10:00 and 17:00 ET Monday to Friday and 10:00 ET on Saturday and
Sunday. Quiet hours are 23:00 to 06:00 ET: nothing goes to Telegram then.
Everything is computed from the ET wall clock, so a DST change moves no
sitting. Inputs and results are timezone-aware datetimes (results in UTC)."""

from datetime import UTC, datetime, time, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
QUIET_FROM = time(23, 0)
QUIET_TO = time(6, 0)


def _hours(day: datetime) -> tuple[int, ...]:
    return (10, 17) if day.weekday() < 5 else (10,)


def _at(day: datetime, hour: int) -> datetime:
    return datetime(day.year, day.month, day.day, hour, 0, tzinfo=ET)


def next_sitting(now: datetime) -> datetime:
    """The first sitting strictly after `now`, in UTC."""
    local = now.astimezone(ET)
    for add in range(0, 4):
        day = local + timedelta(days=add)
        for hour in _hours(day):
            at = _at(day, hour)
            if at > local:
                return at.astimezone(UTC)
    raise AssertionError("unreachable: a sitting falls within three days")


def last_sitting(now: datetime) -> datetime:
    """The latest sitting at or before `now`, in UTC."""
    local = now.astimezone(ET)
    for sub in range(0, 4):
        day = local - timedelta(days=sub)
        for hour in reversed(_hours(day)):
            at = _at(day, hour)
            if at <= local:
                return at.astimezone(UTC)
    raise AssertionError("unreachable: a sitting falls within three days")


def quiet(now: datetime) -> bool:
    """True from 23:00 up to (not including) 06:00 ET."""
    t = now.astimezone(ET).time()
    return t >= QUIET_FROM or t < QUIET_TO
