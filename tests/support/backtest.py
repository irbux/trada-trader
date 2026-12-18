"""Helpers for backtest tests: a fixed strategy, test prereg/limits, simple histories."""

from __future__ import annotations

from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Mapping

import trada.data
from trada.config import Limits
from trada.data.bars import Bar, History, regular_bar
from trada.data.calendar import ExchangeCalendar, load_calendar
from trada.models import AccountSnapshot
from trada.prereg import load_registration, Prereg
from trada.strategy.base import register


D = Decimal


CAL_PATH = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"


PREREG_PATH = Path(__file__).resolve().parent.parent.parent / "prereg" / "base-trend-001.toml"


def calendar() -> ExchangeCalendar:
    return load_calendar(CAL_PATH)


class FixedStrategy:
    """A test strategy with settable weights. It needs no warm-up."""

    name = "test_fixed"
    version = 1
    weights: Mapping[str, Decimal] = {}

    def warmup_sessions(self, params):
        return 0

    def target_weights(self, view, for_session, params):
        return {s: self.weights.get(s, D(0)) for s in view.symbols}


FIXED = FixedStrategy()


register(FIXED)


def base_prereg() -> Prereg:
    return load_registration(PREREG_PATH)


def make_prereg(symbols=("AAA",), equity="300", strategy="test_fixed") -> Prereg:
    p = base_prereg()
    raw = {**p.raw, "strategy": {**p.raw["strategy"], "name": strategy}}
    return replace(p, symbols=tuple(symbols), initial_equity_usd=D(equity), raw=raw,
                   grid_order=((1, 1),), trials=1)


def make_limits(**overrides) -> Limits:
    values = dict(
        allowed_symbols=("AAA", "BBB", "CCC"), allowed_order_types=("market",),
        max_order_notional=D("25000"), max_orders_per_session=10,
        max_turnover_per_session=D("0.50"), max_weight_per_symbol=D("1.0"),
        max_gross_exposure=D("1.0"), min_cash_buffer=D("0.02"),
        daily_loss_limit=D("0.03"), max_drawdown_from_peak=D("0.15"),
        max_price_deviation=D("0.01"), buy_reserve=D("0.05"),
    )
    values.update({k: D(str(v)) if not isinstance(v, (tuple, int)) else v for k, v in overrides.items()})
    return Limits(**values)


def sessions(cal: ExchangeCalendar, start: date, end: date) -> tuple[date, ...]:
    return cal.sessions_between(start, end)


def flat_history(cal: ExchangeCalendar, symbols, start: date, end: date,
                 price="100", *, open_price=None, dividends=None, splits=None,
                 bar_classes=None) -> History:
    days = cal.sessions_between(start, end)
    bars: dict[str, tuple[Bar, ...]] = {}
    for symbol in symbols:
        series = []
        for day in days:
            cls = (bar_classes or {}).get((symbol, day), "regular")
            if cls == "regular":
                o = D(open_price) if open_price is not None else D(price)
                series.append(regular_bar(day, o, max(o, D(price)), min(o, D(price)), D(price)))
            else:
                series.append(Bar(day, cls, volume=D(1000) if cls == "no_eligible_price" else None))
        bars[symbol] = tuple(series)
    return History(calendar=cal, start=start, bars=bars,
                   dividends=dividends or {}, splits=splits or {})


UTC = __import__("datetime").timezone.utc


NOON = __import__("datetime").datetime(2005, 2, 1, 12, tzinfo=UTC)


def _acc(equity="1000", cash=None):
    eq = D(equity)
    return AccountSnapshot(eq, D(cash) if cash is not None else eq, eq, "active", False, NOON)
