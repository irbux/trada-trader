"""The SPY buy-and-hold benchmark (design C.7, A.9).

A separate small book with the cash-budget convention. It uses the same fill,
cost, fee, receivable and mark code as the engine. It has no limits and no kill
state. Its state crosses fold borders through initial_state and final_state.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping

from trada.data.bars import History, carried_mark
from trada.data.events import distribution_per_old_share, is_known_before_open
from trada.fees import buy_fees, compute_day_fees, fill_price
from trada.prereg import Prereg, Sizing
from trada.sizing import floor_step

ZERO = Decimal(0)
ONE = Decimal(1)


@dataclass(frozen=True)
class BenchmarkDay:
    day: date
    equity: Decimal
    cash: Decimal


@dataclass(frozen=True)
class BenchmarkResult:
    days: tuple[BenchmarkDay, ...]
    final_cash: Decimal
    final_positions: Mapping[str, Decimal]
    fees_paid: Decimal


def _max_quantity(cash: Decimal, open_price: Decimal, cost_per_side: Decimal,
                  step: Decimal, fees, multiplier: Decimal) -> Decimal:
    if open_price <= ZERO or cash <= ZERO:
        return ZERO
    unit = open_price * (ONE + cost_per_side)
    qty = floor_step(cash / unit, step)
    for _ in range(100):
        if qty <= ZERO:
            return ZERO
        fee = buy_fees([(qty, qty * open_price)], fees, multiplier)
        if qty * unit + fee <= cash:
            return qty
        qty = floor_step(qty - step, step)
    return ZERO


def run_benchmark(history: History, prereg: Prereg, sizing: Sizing, *,
                  start: date, end: date, pair: tuple[int, int],
                  initial_cash: Decimal | None = None,
                  initial_positions: Mapping[str, Decimal] | None = None) -> BenchmarkResult:
    calendar = history.calendar
    symbol = prereg.benchmark
    multiplier = Decimal(pair[0])
    cost_per_side = prereg.costs.per_side * multiplier
    fees = prereg.fees
    step = sizing.quantity_step
    sessions = calendar.sessions_between(start, end)
    cash = initial_cash if initial_cash is not None else prereg.initial_equity_usd
    positions: dict[str, Decimal] = dict(initial_positions or {})
    receivables: list[tuple[date, Decimal]] = []  # (release_session, amount)
    deferred: list[tuple[date, Decimal, date | None]] = []
    days: list[BenchmarkDay] = []
    fees_paid = ZERO
    invested = bool(positions)

    for e in sessions:
        d = calendar.session_before(e)
        positions_before = dict(positions)
        # Actions of e.
        for split in history.splits.get(symbol, ()):
            if split.ex_date == e and is_known_before_open(split.announced_on, split.evidence_kind, d):
                positions[symbol] = positions.get(symbol, ZERO) * split.factor
        for div in history.dividends.get(symbol, ()):
            if div.ex_date != e:
                continue
            dist = distribution_per_old_share((div,), history.splits.get(symbol, ()), e)
            from trada.backtest.engine import _round_cent
            amount = _round_cent(positions_before.get(symbol, ZERO) * dist)
            if amount <= ZERO:
                continue
            known = is_known_before_open(div.announced_on, div.evidence_kind, d)
            release = calendar.session_after(div.pay_date) if div.pay_date else None
            if known:
                receivables.append((release, amount))
            else:
                deferred.append((e, amount, div.pay_date))
        # Investment open: the first open, then the first regular open of each month.
        bar = history.bar_on(symbol, e)
        is_month_open = calendar.is_month_start(e)
        if bar is not None and bar.bar_class == "regular" and bar.open is not None:
            if (not invested) or is_month_open:
                # Release receivables due at this open first.
                still = []
                for release, amount in receivables:
                    if release is not None and release <= e:
                        cash += amount
                    else:
                        still.append((release, amount))
                receivables = still
                qty = _max_quantity(cash, bar.open, cost_per_side, step, fees, multiplier)
                if qty > ZERO and qty * bar.open >= sizing.min_order_notional_usd:
                    price = fill_price(bar.open, "buy", cost_per_side)
                    value = qty * price
                    fee = compute_day_fees([(qty, value)], [], fees, multiplier)["total"]
                    cash -= value + fee
                    fees_paid += fee
                    positions[symbol] = positions.get(symbol, ZERO) + qty
                    invested = True
        # Release receivables due at this open (when no investment happened).
        still = []
        for release, amount in receivables:
            if release is not None and release <= e:
                cash += amount
            else:
                still.append((release, amount))
        receivables = still
        # Post deferred at the close.
        remaining = []
        for ex, amount, pay in deferred:
            if ex <= e:
                receivables.append((calendar.session_after(pay) if pay else None, amount))
            else:
                remaining.append((ex, amount, pay))
        deferred = remaining
        # Mark at the close.
        if bar is not None and bar.valid_close:
            mark = bar.close
        else:
            mark = carried_mark(history.bars_of(symbol), history.dividends.get(symbol, ()),
                                history.splits.get(symbol, ()), execution_session=e,
                                decision_session=d, known_only=False) if d else None
        equity = cash + positions.get(symbol, ZERO) * (mark or ZERO) + sum((a for _, a in receivables), ZERO)
        days.append(BenchmarkDay(e, equity, cash))

    return BenchmarkResult(tuple(days), cash, positions, fees_paid)