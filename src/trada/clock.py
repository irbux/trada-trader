"""Clocks and the market calendar.

This is the only module that reads the system time. Every other module uses an
injected ``Clock``.
"""

from __future__ import annotations

import time as _time
from datetime import date, datetime, time, timedelta, timezone
from typing import Protocol
from zoneinfo import ZoneInfo

UTC = timezone.utc


def format_ts(value: datetime) -> str:
    """Format an aware datetime as UTC ISO 8601 with microseconds and ``Z``."""
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("timestamp must be timezone aware")
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def parse_ts(text: str) -> datetime:
    """Parse an ISO 8601 timestamp that carries a time zone. Return UTC."""
    if not isinstance(text, str) or not text:
        raise ValueError("timestamp must be a non-empty string")
    value = datetime.fromisoformat(text)
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"timestamp has no time zone: {text!r}")
    return value.astimezone(UTC)


class Clock(Protocol):
    def now(self) -> datetime: ...

    def sleep(self, seconds: float) -> None: ...


class SystemClock:
    """The real UTC clock."""

    kind = "system"

    def now(self) -> datetime:
        return datetime.now(UTC)

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            _time.sleep(seconds)


class FixedClock:
    """A clock that moves only when told to. ``sleep`` advances it."""

    kind = "fixed"

    def __init__(self, value: datetime) -> None:
        self._now = _aware(value)

    def now(self) -> datetime:
        return self._now

    def set(self, value: datetime) -> None:
        self._now = _aware(value)

    def advance(self, seconds: float) -> None:
        self._now = self._now + timedelta(seconds=seconds)

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            self.advance(seconds)


def _aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("FixedClock needs a timezone-aware datetime")
    return value.astimezone(UTC)


class MarketCalendar(Protocol):
    def is_session_day(self, day: date) -> bool: ...


class WeekdayCalendar:
    """Monday to Friday. It knows no market holiday (placeholder until trada-0007)."""

    def is_session_day(self, day: date) -> bool:
        return day.weekday() < 5


def local_time(now: datetime, tz_name: str) -> datetime:
    return now.astimezone(ZoneInfo(tz_name))


def session_date(now: datetime, tz_name: str) -> date:
    """The session date is the date in the session time zone."""
    return local_time(now, tz_name).date()


def in_window(now: datetime, tz_name: str, start: time, end: time) -> bool:
    local = local_time(now, tz_name).time().replace(tzinfo=None)
    return start <= local <= end
