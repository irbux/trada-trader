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
from trada.data.events import Dividend, is_known_before_open, split_factor_on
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
    turnover: Decimal = ZERO


@dataclass(frozen=True)
class BenchmarkState:
    cash: Decimal
    positions: Mapping[str, Decimal]
    receivables: tuple[tuple[date | None, Decimal], ...] = ()
    deferred: tuple[tuple[date | None, Decimal, date | None, str, Decimal, Decimal, Decimal], ...] = ()
    invested: bool = False


@dataclass(frozen=True)
class BenchmarkResult:
    days: tuple[BenchmarkDay, ...]
    final_cash: Decimal
    final_positions: Mapping[str, Decimal]
    fees_paid: Decimal
    costs_paid: Decimal = ZERO
    final_state: BenchmarkState | None = None


def _max_quantity(cash: Decimal, open_price: Decimal, cost_per_side: Decimal,
                  step: Decimal, fees, multiplier: Decimal) -> Decimal:
    """The greatest quantity on the step grid that the cash covers with costs and
    fees (C.7, R14/S9). The total cost rises with quantity, so a binary search over
    the number of steps finds it exactly, with no fixed decrement limit."""
    if open_price <= ZERO or cash <= ZERO or step <= ZERO:
        return ZERO
    unit = open_price * (ONE + cost_per_side)

    def total(qty: Decimal) -> Decimal:
        return qty * unit + buy_fees([(qty, qty * open_price)], fees, multiplier)

    high = int(cash / unit / step)
    if high <= 0:
        return ZERO
    if total(high * step) <= cash:
        return high * step
    lo = 0
    while lo < high:
        mid = (lo + high + 1) // 2
        if total(mid * step) <= cash:
            lo = mid
        else:
            high = mid - 1
    return lo * step


def run_benchmark(history: History, prereg: Prereg, sizing: Sizing, *,
                  start: date, end: date, pair: tuple[int, int],
                  initial_cash: Decimal | None = None,
                  initial_positions: Mapping[str, Decimal] | None = None,
                  initial_state: BenchmarkState | None = None) -> BenchmarkResult:
    from trada.backtest.engine import (BacktestError, _posting_session, _release_session,
                                       _round_cent, _settlement_posting_session)
    calendar = history.calendar
    symbol = prereg.benchmark
    multiplier = Decimal(pair[0])
    cost_per_side = prereg.costs.per_side * multiplier
    fees = prereg.fees
    step = sizing.quantity_step
    sessions = calendar.sessions_between(start, end)
    if initial_state is not None:
        cash = initial_state.cash
        positions = dict(initial_state.positions)
        receivables = list(initial_state.receivables)
        deferred = list(initial_state.deferred)
        invested = initial_state.invested
    else:
        cash = initial_cash if initial_cash is not None else prereg.initial_equity_usd
        positions = dict(initial_positions or {})
        receivables = []
        deferred = []
        invested = bool(positions)
    days: list[BenchmarkDay] = []
    fees_paid = ZERO
    costs_paid = ZERO
    divs = history.dividends.get(symbol, ())
    splits = history.splits.get(symbol, ())
    posting = {dv: _posting_session(calendar, dv) for dv in divs}

    for e in sessions:
        d = calendar.session_before(e)
        close_d = calendar.close_time(d) if d is not None else None
        positions_before = dict(positions)
        # Actions of e: a known split keeps exact decimal quantities (Q4/S8). A
        # documented settlement applies the same way as the engine (R7/S5).
        for split in splits:
            if split.ex_date != e or not is_known_before_open(split.announced_on, split.evidence_kind,
                                                              d, split.announced_at, close_d):
                continue
            new_qty = positions.get(symbol, ZERO) * split.factor
            positions[symbol] = new_qty
            # A later split carries a frozen settlement residual; the claim is fixed (Q-B).
            deferred = [(ps, amt, pay, kind, res * split.factor if kind == "cash_in_lieu" else res,
                         frozen, rate)
                        for ps, amt, pay, kind, res, frozen, rate in deferred]
            if split.has_documented_settlement:
                if split.cash_in_lieu_announced_on is None:
                    raise BacktestError(
                        f"{symbol}: cash-in-lieu settlement on {e} has no notice date (Q-A)")
                rounded = floor_step(new_qty, step)
                residual = new_qty - rounded
                if residual > ZERO:
                    claim = _round_cent(residual * split.cash_in_lieu_amount)
                    release = _release_session(calendar, split.cash_in_lieu_pay_date)
                    settle_known = is_known_before_open(split.cash_in_lieu_announced_on,
                                                        split.cash_in_lieu_evidence_kind, d,
                                                        split.cash_in_lieu_announced_at, close_d)
                    if settle_known:
                        positions[symbol] = rounded
                        receivables.append((release, claim))
                    else:
                        settle_ps = _settlement_posting_session(calendar, split, e)
                        deferred.append((settle_ps, claim, split.cash_in_lieu_pay_date,
                                         "cash_in_lieu", residual, residual,
                                         split.cash_in_lieu_amount))
        for div in divs:
            if div.ex_date != e:
                continue
            dist = div.amount * split_factor_on(splits, e)
            amount = _round_cent(positions_before.get(symbol, ZERO) * dist)
            if amount <= ZERO:
                continue
            ps = posting[div]
            release = _release_session(calendar, div.pay_date) if div.pay_date else None
            if ps is not None and ps <= e and is_known_before_open(div.announced_on, div.evidence_kind, d,
                                                div.announced_at, close_d):
                receivables.append((release, amount))
            else:
                deferred.append((ps, amount, div.pay_date, "dividend", ZERO, ZERO, ZERO))
        # Mark before the investment (carried close of d).
        bar = history.bar_on(symbol, e)
        mark_pre = carried_mark(history.bars_of(symbol), divs, splits, execution_session=e,
                                decision_session=d, known_only=True, close_time=close_d) if d else None
        equity_pre = cash + positions.get(symbol, ZERO) * (mark_pre or ZERO) + sum((a for _, a in receivables), ZERO)
        turnover = ZERO
        # Investment open: the first open, then the first regular open of each month.
        is_month_open = calendar.is_month_start(e)
        if bar is not None and bar.bar_class == "regular" and bar.open is not None:
            if (not invested) or is_month_open:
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
                    costs_paid += abs(value - qty * bar.open)
                    cash -= value + fee
                    fees_paid += fee
                    positions[symbol] = positions.get(symbol, ZERO) + qty
                    invested = True
                    turnover = (qty * bar.open) / equity_pre if equity_pre > ZERO else ZERO
        # Release receivables due at this open (when no investment happened).
        still = []
        for release, amount in receivables:
            if release is not None and release <= e:
                cash += amount
            else:
                still.append((release, amount))
        receivables = still
        # Post deferred at their own posting session close.
        remaining = []
        for ps, amount, pay, kind, residual, frozen, rate in deferred:
            if ps is None or ps > e:
                remaining.append((ps, amount, pay, kind, residual, frozen, rate))
                continue
            if kind == "cash_in_lieu":
                # Remove and pay only the held part of the residual; an intervening
                # sale already paid the sold part at the market price (B1, Q-B).
                held = positions.get(symbol, ZERO)
                held_part = min(residual, held)
                if held_part <= ZERO:
                    continue
                # Multiply the numerator before dividing; round the claim once (W5).
                amount = _round_cent(frozen * rate * held_part / residual)
                positions[symbol] = held - held_part
            receivables.append((_release_session(calendar, pay) if pay else None, amount))
        deferred = remaining
        # A documented termination retires the position at the close of its last bar
        # and posts the proceeds rate as a receivable (Q-C, A.2), same as the engine.
        term = history.terminations.get(symbol)
        if term is not None and term.day == e:
            if term.proceeds is None:
                raise BacktestError(
                    f"{symbol}: termination on {e} has unresolved consideration (no proceeds)")
            value = _round_cent(positions.get(symbol, ZERO) * term.proceeds)
            positions[symbol] = ZERO
            receivables.append((_release_session(calendar, e), value))
        # Mark at the close.
        if bar is not None and bar.valid_close:
            mark = bar.close
        else:
            close_divs = [dv for dv in divs if posting[dv] is not None and posting[dv] <= e]
            mark = carried_mark(history.bars_of(symbol), close_divs, splits, execution_session=e,
                                decision_session=d, known_only=False, close_time=close_d) if d else None
        equity = cash + positions.get(symbol, ZERO) * (mark or ZERO) + sum((a for _, a in receivables), ZERO)
        days.append(BenchmarkDay(e, equity, cash, turnover))

    state = BenchmarkState(cash, positions, tuple(receivables), tuple(deferred), invested)
    return BenchmarkResult(tuple(days), cash, positions, fees_paid, costs_paid, state)
