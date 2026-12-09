"""Versioned exchange calendar. It reads the committed JSON file (design C.2).

The calendar gives the regular sessions, the exceptional closures and the
scheduled early closes. The fold dates of A.6 are computed from it, never from
an option. The loader refuses a file whose hash differs from the registration.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, time
from pathlib import Path

from trada.canonical import sha256_hex

CALENDAR_SCHEMA_FIELDS = frozenset({
    "name", "version", "timezone", "start", "end", "generated_utc", "generator",
    "notes", "sessions", "exceptional_closures", "early_closes",
})


class CalendarError(ValueError):
    """The calendar file is not valid or does not match the registration."""


def _date(text: object, where: str) -> date:
    if not isinstance(text, str):
        raise CalendarError(f"{where}: must be a date string")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise CalendarError(f"{where}: not a date: {text!r}") from exc


@dataclass(frozen=True)
class ExceptionalClosure:
    day: date
    reason: str


@dataclass(frozen=True)
class EarlyClose:
    day: date
    close: str
    reason: str


class ExchangeCalendar:
    """The regular sessions of one exchange, from a versioned JSON file."""

    def __init__(self, *, name: str, version: int, timezone: str,
                 sessions: tuple[date, ...], closures: tuple[ExceptionalClosure, ...],
                 early_closes: tuple[EarlyClose, ...], sha256: str) -> None:
        if not sessions:
            raise CalendarError("the calendar has no session")
        if any(b <= a for a, b in zip(sessions, sessions[1:])):
            raise CalendarError("the sessions must increase with no duplicate")
        self.name = name
        self.version = version
        self.timezone = timezone
        self.sessions = sessions
        self.closures = closures
        self.early_closes = early_closes
        self.sha256 = sha256
        self._index = {day: i for i, day in enumerate(sessions)}
        self._session_set = frozenset(sessions)
        self._early_close = {e.day: e.close for e in early_closes}

    def close_time(self, day: date) -> time:
        """The scheduled close of a session in the exchange timezone (A.8).

        A regular session closes at 16:00; a scheduled early close uses its own
        time. The known-terms rule compares a notice time with this close.
        """
        text = self._early_close.get(day, "16:00")
        hour, minute = text.split(":")
        return time(int(hour), int(minute))

    @property
    def start(self) -> date:
        return self.sessions[0]

    @property
    def end(self) -> date:
        return self.sessions[-1]

    def is_session_day(self, day: date) -> bool:
        return day in self._session_set

    def index_of(self, day: date) -> int:
        try:
            return self._index[day]
        except KeyError as exc:
            raise CalendarError(f"{day.isoformat()} is not a session") from exc

    def session_at(self, index: int) -> date:
        if not 0 <= index < len(self.sessions):
            raise CalendarError(f"session index {index} is outside the calendar")
        return self.sessions[index]

    def session_before(self, day: date) -> date | None:
        """The last session strictly before ``day`` (or None)."""
        i = self._bisect(day)
        return self.sessions[i - 1] if i > 0 else None

    def session_on_or_before(self, day: date) -> date | None:
        i = self._bisect(day)
        if i < len(self.sessions) and self.sessions[i] == day:
            return day
        return self.sessions[i - 1] if i > 0 else None

    def session_after(self, day: date) -> date | None:
        i = self._bisect(day)
        if i < len(self.sessions) and self.sessions[i] == day:
            i += 1
        return self.sessions[i] if i < len(self.sessions) else None

    def _bisect(self, day: date) -> int:
        lo, hi = 0, len(self.sessions)
        while lo < hi:
            mid = (lo + hi) // 2
            if self.sessions[mid] < day:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def sessions_between(self, start: date, end: date) -> tuple[date, ...]:
        """Every session from ``start`` to ``end``, both included."""
        lo = self._bisect(start)
        hi = self._bisect(end)
        if hi < len(self.sessions) and self.sessions[hi] == end:
            hi += 1
        return self.sessions[lo:hi]

    def last_session_of_month(self, year: int, month: int) -> date | None:
        if month == 12:
            nxt = date(year + 1, 1, 1)
        else:
            nxt = date(year, month + 1, 1)
        i = self._bisect(nxt)
        if i == 0:
            return None
        day = self.sessions[i - 1]
        return day if (day.year, day.month) == (year, month) else None

    def first_session_of_month(self, year: int, month: int) -> date | None:
        i = self._bisect(date(year, month, 1))
        if i >= len(self.sessions):
            return None
        day = self.sessions[i]
        return day if (day.year, day.month) == (year, month) else None

    def anchor_session(self, for_session: date) -> date | None:
        """The last session of the calendar month before the month of ``for_session``
        (A.1, D.6). The strategy anchor; no other session can replace it."""
        year, month = for_session.year, for_session.month
        prev_year, prev_month = (year - 1, 12) if month == 1 else (year, month - 1)
        return self.last_session_of_month(prev_year, prev_month)

    def is_month_start(self, day: date) -> bool:
        return self.first_session_of_month(day.year, day.month) == day

    def is_month_end(self, day: date) -> bool:
        return self.last_session_of_month(day.year, day.month) == day

    def yearly_counts(self) -> dict[int, int]:
        counts: dict[int, int] = {}
        for day in self.sessions:
            counts[day.year] = counts.get(day.year, 0) + 1
        return counts


def load_calendar(path: str | Path) -> ExchangeCalendar:
    """Read and validate the calendar JSON file. Compute its SHA-256."""
    raw = Path(path).read_bytes()
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise CalendarError(f"the calendar file is not JSON: {exc}") from exc
    if not isinstance(doc, dict) or set(doc) != CALENDAR_SCHEMA_FIELDS:
        raise CalendarError("the calendar file has wrong fields")
    name = doc["name"]
    version = doc["version"]
    tz = doc["timezone"]
    if not isinstance(name, str) or not name:
        raise CalendarError("calendar.name must be a non-empty string")
    if isinstance(version, bool) or not isinstance(version, int) or version < 1:
        raise CalendarError("calendar.version must be a positive integer")
    if not isinstance(tz, str) or not tz:
        raise CalendarError("calendar.timezone must be a non-empty string")
    if not isinstance(doc["sessions"], list):
        raise CalendarError("calendar.sessions must be a list")
    sessions = tuple(_date(s, "sessions") for s in doc["sessions"])
    closures: list[ExceptionalClosure] = []
    if not isinstance(doc["exceptional_closures"], list):
        raise CalendarError("calendar.exceptional_closures must be a list")
    for item in doc["exceptional_closures"]:
        if not isinstance(item, dict) or set(item) != {"date", "reason"}:
            raise CalendarError("an exceptional closure must have date and reason")
        closures.append(ExceptionalClosure(_date(item["date"], "closure.date"), str(item["reason"])))
    early: list[EarlyClose] = []
    if not isinstance(doc["early_closes"], list):
        raise CalendarError("calendar.early_closes must be a list")
    for item in doc["early_closes"]:
        if not isinstance(item, dict) or set(item) != {"date", "close", "reason"}:
            raise CalendarError("an early close must have date, close and reason")
        early.append(EarlyClose(_date(item["date"], "early.date"), str(item["close"]),
                                str(item["reason"])))
    return ExchangeCalendar(name=name, version=version, timezone=tz, sessions=sessions,
                            closures=tuple(closures), early_closes=tuple(early),
                            sha256=sha256_hex(raw))


# The known yearly session counts 2005 to 2025 (test T24, design A.6 / C.2).
T24_COUNTS = (252, 251, 251, 253, 252, 252, 252, 250, 252, 252, 252,
              252, 251, 251, 252, 253, 252, 251, 250, 252, 250)


def check_t24(calendar: ExchangeCalendar) -> None:
    """Refuse a calendar whose yearly counts 2005 to 2025 differ from T24."""
    counts = calendar.yearly_counts()
    for offset, expected in enumerate(T24_COUNTS):
        year = 2005 + offset
        got = counts.get(year, 0)
        if got != expected:
            raise CalendarError(f"T24: {year} has {got} sessions, expected {expected}")


@dataclass(frozen=True)
class Fold:
    train_start: date
    train_end: date
    gap_start: date
    gap_end: date
    test_start: date
    test_end: date


def compute_folds(calendar: ExchangeCalendar, *, train_sessions: int, gap_sessions: int,
                  test_sessions: int, step_sessions: int, first_train_open: date,
                  count: int) -> tuple[Fold, ...]:
    """Compute the walk-forward folds from the calendar anchor (design A.6).

    The first training window opens at ``first_train_open``. Each window has
    ``train_sessions`` sessions, then a gap of ``gap_sessions``, then a test
    window of ``test_sessions``. The next training window steps by
    ``step_sessions`` from the same anchor.
    """
    anchor = calendar.index_of(first_train_open)
    folds: list[Fold] = []
    for n in range(count):
        i = anchor + n * step_sessions
        train = calendar.sessions[i:i + train_sessions]
        gap = calendar.sessions[i + train_sessions:i + train_sessions + gap_sessions]
        test = calendar.sessions[i + train_sessions + gap_sessions:
                                 i + train_sessions + gap_sessions + test_sessions]
        if len(train) != train_sessions or len(gap) != gap_sessions or len(test) != test_sessions:
            raise CalendarError(f"fold {n + 1} does not fit in the calendar")
        folds.append(Fold(train[0], train[-1], gap[0], gap[-1], test[0], test[-1]))
    return tuple(folds)