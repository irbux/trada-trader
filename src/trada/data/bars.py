"""Bars, the history, the look-ahead-safe view and the total-return index (C.1, C.2, A.8).

A bar has a date and no time of day (T89). The volume sets the bar class only;
no other code reads it. The view holds bars with date <= decision_session and
has no volume, so a strategy cannot read a later bar or a split-adjusted volume.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from types import MappingProxyType
from typing import Mapping

from trada.data.calendar import ExchangeCalendar
from trada.data.events import (Dividend, Split, Termination, distribution_per_old_share,
                               is_known_before_open, split_factor_on)

ZERO = Decimal(0)
ONE = Decimal(1)
BAR_CLASSES = frozenset({"regular", "no_trade", "no_eligible_price"})


class DataError(ValueError):
    """The data is missing a required field or is inconsistent."""


@dataclass(frozen=True)
class Bar:
    day: date
    bar_class: str
    open: Decimal | None = None
    high: Decimal | None = None
    low: Decimal | None = None
    close: Decimal | None = None
    volume: Decimal | None = None
    vendor_adj_close: Decimal | None = None

    def __post_init__(self) -> None:
        if self.bar_class not in BAR_CLASSES:
            raise DataError(f"unknown bar class {self.bar_class!r}")

    @property
    def valid_close(self) -> bool:
        return self.bar_class == "regular" and self.close is not None and self.close > ZERO


def regular_bar(day: date, open_: Decimal, high: Decimal, low: Decimal, close: Decimal,
                volume: Decimal = ZERO, vendor_adj_close: Decimal | None = None) -> Bar:
    return Bar(day, "regular", open_, high, low, close, volume, vendor_adj_close)


def _known_by_close(action, decision_session: date, close_time) -> bool:
    """A distribution enters the strategy signal at decision ``d`` only when its terms
    are known by the close of ``d`` (A.8, ruling L-1). A notice dated before ``d``, or
    timed before the close of ``d``, is known. A distribution with no notice date is
    known at the close of its posting session (its ex-date, which is <= ``d`` here).
    Once known, it stays in the series from its ex-date in every later view."""
    if action.announced_on is None:
        return True
    return is_known_before_open(action.announced_on, action.evidence_kind,
                                decision_session, action.announced_at, close_time)


def total_return_series(bars: tuple[Bar, ...], dividends: tuple[Dividend, ...],
                        splits: tuple[Split, ...]) -> tuple[Decimal, ...]:
    """The forward total-return index (A.8). The index at t uses data up to t only.

    TR[t] / TR[t-1] = (F * close[t] + D) / close[t-1]. A bar with no valid close
    carries the last valid close on the CURRENT share basis: (prev - D) / F. A
    pure split on a no-trade session therefore gives no economic gain (R15/S8).
    """
    out: list[Decimal] = []
    prev_close: Decimal | None = None
    prev_tr: Decimal | None = None
    for bar in bars:
        factor = split_factor_on(splits, bar.day)
        dist = distribution_per_old_share(dividends, splits, bar.day)
        if bar.valid_close:
            close = bar.close
        elif prev_close is None:
            close = ONE
        else:
            close = (prev_close - dist) / factor
        if prev_close is None or prev_tr is None:
            value = close
        else:
            value = prev_tr * (factor * close + dist) / prev_close
        out.append(value)
        prev_close = close
        prev_tr = value
    return tuple(out)


class HistoryView:
    """Bars and the index up to ``decision_session`` only. No volume (C.1, D.1).

    ``anchor`` is the calendar month-end before the execution month (A.1, D.6);
    ``terminated`` holds the symbols with a documented termination known by the
    decision session. Both come from the shared calendar rule, not the strategy.
    """

    def __init__(self, *, decision_session: date, symbols: tuple[str, ...],
                 axis: tuple[date, ...], dates_by_symbol: Mapping[str, tuple[date, ...]],
                 closes: Mapping[str, tuple[Decimal, ...]],
                 returns: Mapping[str, tuple[Decimal, ...]],
                 anchor: date | None, terminated: frozenset[str]) -> None:
        self.decision_session = decision_session
        self.symbols = symbols
        self.anchor = anchor
        self.terminated = terminated
        self._axis = axis
        self._dates = dict(dates_by_symbol)
        self._closes = dict(closes)
        self._returns = dict(returns)

    def dates(self) -> tuple[date, ...]:
        return self._axis

    def symbol_dates(self, symbol: str) -> tuple[date, ...]:
        return self._dates[symbol]

    def close(self, symbol: str) -> tuple[Decimal, ...]:
        return self._closes[symbol]

    def total_return(self, symbol: str) -> tuple[Decimal, ...]:
        return self._returns[symbol]


class History:
    """The full bars and events of one run. Only the engine and the signal source hold it."""

    def __init__(self, *, calendar: ExchangeCalendar, start: date,
                 bars: Mapping[str, tuple[Bar, ...]],
                 dividends: Mapping[str, tuple[Dividend, ...]] | None = None,
                 splits: Mapping[str, tuple[Split, ...]] | None = None,
                 terminations: Mapping[str, Termination] | None = None) -> None:
        self.calendar = calendar
        self.start = start
        # The shared verified input is read-only: no run or report may alter it (R-8).
        self.bars = MappingProxyType({s: tuple(sorted(b, key=lambda x: x.day)) for s, b in bars.items()})
        self.dividends = MappingProxyType({s: tuple(sorted(d, key=lambda x: x.ex_date))
                                           for s, d in (dividends or {}).items()})
        self.splits = MappingProxyType({s: tuple(sorted(x, key=lambda x: x.ex_date))
                                        for s, x in (splits or {}).items()})
        self.terminations = MappingProxyType(dict(terminations or {}))
        for symbol, series in self.bars.items():
            if any(b.day <= a.day for a, b in zip(series, series[1:])):
                raise DataError(f"{symbol}: bar dates must increase with no duplicate")

    @property
    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted(self.bars))

    def bars_of(self, symbol: str) -> tuple[Bar, ...]:
        return self.bars.get(symbol, ())

    def bar_on(self, symbol: str, day: date) -> Bar | None:
        for bar in self.bars.get(symbol, ()):
            if bar.day == day:
                return bar
            if bar.day > day:
                break
        return None

    def as_of(self, decision_session: date, symbols: tuple[str, ...] | None = None,
              for_session: date | None = None) -> HistoryView:
        """Build a view with bars and events up to ``decision_session`` only (D.1).

        The anchor is the calendar month-end before the month of ``for_session``
        (the execution session, defaulting to the session after the decision). A
        symbol with a documented termination on or before the decision is marked
        terminated so the strategy gives it weight 0 (A.1, D.6).
        """
        chosen = symbols if symbols is not None else self.symbols
        axis = self.calendar.sessions_between(self.start, decision_session)
        execution = for_session if for_session is not None else self.calendar.session_after(decision_session)
        anchor = self.calendar.anchor_session(execution) if execution is not None else None
        close_d = self.calendar.close_time(decision_session)
        terminated = frozenset(s for s in chosen
                               if s in self.terminations and self.terminations[s].day <= decision_session)
        dates_by: dict[str, tuple[date, ...]] = {}
        closes: dict[str, tuple[Decimal, ...]] = {}
        returns: dict[str, tuple[Decimal, ...]] = {}
        for symbol in chosen:
            bars = tuple(b for b in self.bars.get(symbol, ()) if b.day <= decision_session)
            # The signal sees a distribution only when its terms are known by the close
            # of the decision session (L-1). The benchmark and report index keep the
            # full event terms (A.8); this gate is the strategy view only.
            divs = tuple(d for d in self.dividends.get(symbol, ())
                         if d.ex_date <= decision_session and _known_by_close(d, decision_session, close_d))
            spl = tuple(x for x in self.splits.get(symbol, ())
                        if x.ex_date <= decision_session and _known_by_close(x, decision_session, close_d))
            dates_by[symbol] = tuple(b.day for b in bars)
            closes[symbol] = tuple((b.close if b.close is not None else ZERO) for b in bars)
            returns[symbol] = total_return_series(bars, divs, spl)
        return HistoryView(decision_session=decision_session, symbols=tuple(chosen), axis=axis,
                           dates_by_symbol=dates_by, closes=closes, returns=returns,
                           anchor=anchor, terminated=terminated)


def last_valid_close(bars: tuple[Bar, ...], on_or_before: date) -> Bar | None:
    """The last regular bar with a valid close on or before ``on_or_before``."""
    result: Bar | None = None
    for bar in bars:
        if bar.day > on_or_before:
            break
        if bar.valid_close:
            result = bar
    return result


def carried_mark(bars: tuple[Bar, ...], dividends: tuple[Dividend, ...],
                 splits: tuple[Split, ...], *, execution_session: date,
                 decision_session: date, known_only: bool = True,
                 close_time=None) -> Decimal | None:
    """The stale-mark formula of C.5 for one current share at ``execution_session``.

    M is the last valid close up to ``decision_session``. D is the sum of the
    distributions after M and up to ``execution_session``, each converted to the
    original share basis. F is the product of the split factors after M and up
    to ``execution_session``. The mark is (M - D) / F. With ``known_only``, an
    action on ``execution_session`` applies only when it is known before the open.
    """
    base = last_valid_close(bars, decision_session)
    if base is None or base.close is None:
        return None
    m_date = base.day
    m_close = base.close
    factor = ONE
    dist = ZERO
    relevant_splits = [x for x in splits if m_date < x.ex_date <= execution_session]
    for split in relevant_splits:
        if known_only and split.ex_date == execution_session and not is_known_before_open(
                split.announced_on, split.evidence_kind, decision_session,
                split.announced_at, close_time):
            continue
        factor *= split.factor
    for div in dividends:
        if not m_date < div.ex_date <= execution_session:
            continue
        if known_only and div.ex_date == execution_session and not is_known_before_open(
                div.announced_on, div.evidence_kind, decision_session,
                div.announced_at, close_time):
            continue
        between = ONE
        for split in splits:
            if m_date < split.ex_date <= div.ex_date:
                if known_only and split.ex_date == execution_session and not is_known_before_open(
                        split.announced_on, split.evidence_kind, decision_session,
                        split.announced_at, close_time):
                    continue
                between *= split.factor
        dist += div.amount * between
    return (m_close - dist) / factor