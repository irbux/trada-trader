"""The backtest engine (design C.5, A.3, A.7, A.8).

One session at a time: actions of the session, carried marks, the latch check,
one checked plan, fills at the open, releases, fees and the funding test, the
closing account check, and the monthly decision. The engine has no random value,
reads no clock and opens no data; it gets a History. Quantities are exact
decimals; money values are Decimal. Both share modes use the same code path.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from typing import Mapping

from trada.config import Limits
from trada.data.bars import Bar, History, carried_mark, last_valid_close
from trada.data.calendar import ExchangeCalendar
from trada.data.events import Dividend, Split, distribution_per_old_share, is_known_before_open
from trada.fees import compute_day_fees, fill_price
from trada.models import AccountSnapshot, Position
from trada.prereg import Fees, Prereg, Sizing
from trada.rules import FundingInputs, check_account, check_plan
from trada.sizing import PendingIntent, SizingResult, cut_to_book, floor_step, size_plan
from trada.strategy.base import compute_weights, get_strategy

ZERO = Decimal(0)
ONE = Decimal(1)
CENT = Decimal("0.01")
VALID_PAIRS = frozenset({(1, 0), (2, 0), (1, 1)})


class BacktestError(ValueError):
    """The run specification or the data is not valid for a backtest."""


@dataclass(frozen=True)
class Receivable:
    kind: str
    symbol: str
    amount: Decimal
    ex_date: date
    release_session: date | None


@dataclass(frozen=True)
class Entitlement:
    symbol: str
    amount: Decimal
    ex_date: date
    pay_date: date | None


@dataclass(frozen=True)
class KillRecord:
    day: date
    rule: str
    value: Decimal


@dataclass(frozen=True)
class FundingRecord:
    day: date
    obligations: Decimal
    spendable_cash: Decimal


@dataclass(frozen=True)
class BookState:
    as_of: date
    cash: Decimal
    positions: Mapping[str, Decimal]
    receivables: tuple[Receivable, ...] = ()
    pending: tuple[PendingIntent, ...] = ()
    prior_close_equity: Decimal = ZERO
    peak_equity: Decimal = ZERO
    kill: KillRecord | None = None
    funding_failure: FundingRecord | None = None
    deferred: tuple[Entitlement, ...] = ()


@dataclass(frozen=True)
class RunSpec:
    start: date
    end: date
    param_schedule: tuple[tuple[date, Mapping[str, int]], ...]
    pair: tuple[int, int]
    initial_state: BookState | None = None


@dataclass(frozen=True)
class Fill:
    day: date
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    value: Decimal
    event: str


@dataclass(frozen=True)
class DayRecord:
    day: date
    equity: Decimal
    cash: Decimal
    daily_return: Decimal
    gross_exposure: Decimal
    cash_weight: Decimal
    halted: bool
    halt_reason: str
    stale_marks: tuple[str, ...]


@dataclass(frozen=True)
class BacktestResult:
    days: tuple[DayRecord, ...]
    trades: tuple[Fill, ...]
    rejected_plans: tuple[dict, ...]
    halted_sessions: tuple[dict, ...]
    unfilled_orders: tuple[dict, ...]
    first_kill: KillRecord | None
    first_funding_failure: FundingRecord | None
    final_state: BookState
    counters: dict[str, int]
    fees_paid: Decimal
    costs_paid: Decimal
    identity: dict = field(default_factory=dict)


def _release_session(calendar: ExchangeCalendar, pay_date: date) -> date | None:
    """The first regular session strictly after the pay date."""
    return calendar.session_after(pay_date)


def _round_cent(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _equity(cash: Decimal, positions: Mapping[str, Decimal], marks: Mapping[str, Decimal],
            receivables: tuple[Receivable, ...]) -> Decimal:
    value = cash
    for symbol, qty in positions.items():
        mark = marks.get(symbol)
        if mark is not None:
            value += qty * mark
    value += sum((r.amount for r in receivables), ZERO)
    return value


def _active_params(schedule: tuple[tuple[date, Mapping[str, int]], ...],
                   session: date) -> Mapping[str, int]:
    chosen: Mapping[str, int] | None = None
    for day, params in schedule:
        if day <= session:
            chosen = params
        else:
            break
    if chosen is None:
        chosen = schedule[0][1]
    return chosen


def _decision_targets(history: History, prereg: Prereg, spec: RunSpec,
                      max_lookback: int) -> tuple[tuple[date, Mapping[str, Decimal]], ...]:
    """Precompute the target weights at each monthly decision (A.1, A.3, D.6).

    The first decision is at the close before the first month-start on or after
    the start, and not before the warm-up of the longest lookback ends.
    """
    calendar = history.calendar
    strategy = get_strategy(prereg.raw["strategy"]["name"])
    sessions = calendar.sessions_between(spec.start, spec.end)
    if not sessions:
        raise BacktestError("the run range has no session")
    first_month_start = next((d for d in sessions if calendar.is_month_start(d)), sessions[0])
    first_decision = calendar.session_before(first_month_start)
    # Warm-up: the first month-end with at least max_lookback + 1 observations.
    warmup_end = None
    for day in calendar.sessions:
        if calendar.is_month_end(day):
            count = len(calendar.sessions_between(history.start, day))
            if count >= max_lookback + 1:
                warmup_end = day
                break
    if first_decision is None:
        first_decision = warmup_end
    elif warmup_end is not None and warmup_end > first_decision:
        first_decision = warmup_end
    targets: list[tuple[date, Mapping[str, Decimal]]] = []
    if first_decision is None:
        return ()
    for day in calendar.sessions_between(first_decision, spec.end):
        if not calendar.is_month_end(day):
            continue
        next_session = calendar.session_after(day)
        if next_session is None:
            continue
        params = _active_params(spec.param_schedule, next_session)
        if len(calendar.sessions_between(history.start, day)) < int(params["lookback_sessions"]) + 1:
            continue
        view = history.as_of(day, prereg.symbols)
        weights = compute_weights(strategy, view, next_session, params)
        targets.append((next_session, weights))
    return tuple(targets)


def _target_for(targets: tuple[tuple[date, Mapping[str, Decimal]], ...],
                session: date) -> Mapping[str, Decimal] | None:
    chosen: Mapping[str, Decimal] | None = None
    for day, weights in targets:
        if day <= session:
            chosen = weights
        else:
            break
    return chosen


def run_backtest(history: History, prereg: Prereg, limits: Limits, sizing: Sizing,
                 spec: RunSpec) -> BacktestResult:
    if spec.pair not in VALID_PAIRS:
        raise BacktestError(f"pair {spec.pair} is not registered")
    if tuple(spec.pair) not in prereg.walk_forward["stress_pairs"]:
        raise BacktestError(f"pair {spec.pair} is not in the registration")
    calendar = history.calendar
    for day, _ in spec.param_schedule:
        if not calendar.is_month_start(day):
            raise BacktestError(f"parameter schedule date {day} is not a month start")
    cost_multiplier = Decimal(spec.pair[0])
    delay = spec.pair[1]
    cost_per_side = prereg.costs.per_side * cost_multiplier
    fees = prereg.fees
    symbols = prereg.symbols
    max_lookback = max(int(p["lookback_sessions"]) for _, p in spec.param_schedule)
    targets = _decision_targets(history, prereg, spec, max_lookback)

    if spec.initial_state is not None:
        state = spec.initial_state
    else:
        state = BookState(as_of=calendar.session_before(spec.start) or spec.start,
                          cash=prereg.initial_equity_usd, positions={},
                          prior_close_equity=prereg.initial_equity_usd,
                          peak_equity=prereg.initial_equity_usd)

    days: list[DayRecord] = []
    trades: list[Fill] = []
    rejected: list[dict] = []
    halted: list[dict] = []
    unfilled: list[dict] = []
    fees_paid = ZERO
    costs_paid = ZERO
    buffer_breaches = 0
    queue: tuple[PendingIntent, ...] = state.pending

    sessions = calendar.sessions_between(spec.start, spec.end)
    for e in sessions:
        d = calendar.session_before(e)
        positions = dict(state.positions)
        cash = state.cash
        receivables = list(state.receivables)
        deferred = list(state.deferred)
        positions_before = dict(positions)
        latched = state.kill is not None or state.funding_failure is not None

        # 1. Actions of e: known splits apply to positions and pending; freeze and
        #    post the entitlements of the distributions of e (A.8).
        for symbol in symbols:
            for split in history.splits.get(symbol, ()):
                if split.ex_date != e:
                    continue
                if not is_known_before_open(split.announced_on, split.evidence_kind, d):
                    raise BacktestError(f"{symbol}: split on {e} is not known before the open")
                factor = split.factor
                old_qty = positions.get(symbol, ZERO)
                new_qty = old_qty * factor
                if split.cash_in_lieu:
                    rounded = floor_step(new_qty, sizing.quantity_step)
                    residual = new_qty - rounded
                    positions[symbol] = rounded
                    if residual > ZERO:
                        mark = _mark_for(history, symbol, d, e, known_only=True)
                        amount = _round_cent(residual * (mark or ZERO))
                        receivables.append(Receivable("cash_in_lieu", symbol, amount, e,
                                                       _release_session(calendar, e)))
                else:
                    positions[symbol] = new_qty
                queue = tuple(PendingIntent(p.symbol, p.side, p.qty * factor, p.reserved_cost)
                              if p.symbol == symbol else p for p in queue)
        for symbol in symbols:
            divs = [x for x in history.dividends.get(symbol, ()) if x.ex_date == e]
            if not divs:
                continue
            dist = distribution_per_old_share(tuple(divs), history.splits.get(symbol, ()), e)
            amount = _round_cent(positions_before.get(symbol, ZERO) * dist)
            known = all(is_known_before_open(x.announced_on, x.evidence_kind, d) for x in divs)
            pay_date = divs[0].pay_date
            if amount <= ZERO:
                continue
            if known:
                receivables.append(Receivable("dividend", symbol, amount, e,
                                               _release_session(calendar, pay_date) if pay_date else None))
            else:
                deferred.append(Entitlement(symbol, amount, e, pay_date))

        # 2. Carried marks for the plan (known terms only).
        marks: dict[str, Decimal] = {}
        stale: set[str] = set()
        for symbol in symbols:
            mark = _mark_for(history, symbol, d, e, known_only=True)
            if mark is not None:
                marks[symbol] = mark
            base = last_valid_close(history.bars_of(symbol), d) if d else None
            if base is None or base.day != d:
                stale.add(symbol)

        halt_reason = ""
        plan_orders: tuple = ()
        spendable = cash - sum((p.reserved_cost for p in queue if p.side == "buy"), ZERO)
        equity_pre = _equity(cash, positions, marks, tuple(receivables))

        if latched:
            halt_reason = "kill_latched" if state.kill is not None else "funding_latched"
            queue = ()
        else:
            target = _target_for(targets, e)
            if target is not None:
                account = AccountSnapshot(equity_pre, cash, state.prior_close_equity,
                                          "active", False, _noon(e))
                pos_models = {s: Position(s, q, marks.get(s, ZERO)) for s, q in positions.items()}
                if delay == 1:
                    # Execute the plan queued one session before, cut to the book.
                    cut = cut_to_book(queued=queue, marks=marks, stale=frozenset(stale),
                                      account=account, positions=positions, limits=limits,
                                      sizing=sizing, fee_model=fees, cost_per_side=cost_per_side,
                                      order_type="market", time_in_force="day",
                                      cost_multiplier=cost_multiplier)
                    plan_orders = cut.orders
                    queue = ()
                else:
                    result = size_plan(session_date=e, target_weights=target, marks=marks,
                                       stale=frozenset(stale), blocked={}, account=account,
                                       positions=positions, pending=(), limits=limits, sizing=sizing,
                                       share_mode=sizing.share_mode, cost_per_side=cost_per_side,
                                       fee_model=fees, order_type="market", time_in_force="day",
                                       limits_hash="", cost_multiplier=cost_multiplier)
                    if result.infeasible:
                        halt_reason = "infeasible_limits"
                        rejected.append({"day": e.isoformat(), "reason": result.reason})
                    else:
                        plan_orders = result.orders
                if plan_orders and not halt_reason:
                    reserved = {s: m * (ONE + limits.buy_reserve) for s, m in marks.items()}
                    funding = FundingInputs(spendable, reserved, cost_per_side, fees, cost_multiplier)
                    report = check_plan(plan_orders, account, pos_models, marks, limits, funding)
                    if not report.passed:
                        halt_reason = "rejected_plan"
                        rejected.append({"day": e.isoformat(),
                                         "breaches": [b.to_data() for b in report.breaches]})
                        plan_orders = ()
                if delay == 1 and not halt_reason:
                    # Queue the new plan for the next session; reserve the buys.
                    new_target = _target_for(targets, e)
                    if new_target is not None:
                        nxt = size_plan(session_date=e, target_weights=new_target, marks=marks,
                                        stale=frozenset(stale), blocked={}, account=account,
                                        positions=positions, pending=(), limits=limits, sizing=sizing,
                                        share_mode=sizing.share_mode, cost_per_side=cost_per_side,
                                        fee_model=fees, order_type="market", time_in_force="day",
                                        limits_hash="", cost_multiplier=cost_multiplier)
                        queue = tuple(PendingIntent(
                            o.symbol, o.side, o.qty,
                            o.qty * marks[o.symbol] * (ONE + limits.buy_reserve) * (ONE + cost_per_side)
                            if o.side == "buy" else ZERO) for o in nxt.orders)

        # 5. Fills at the open of e.
        day_buys: list[tuple[Decimal, Decimal]] = []
        day_sells: list[tuple[Decimal, Decimal]] = []
        if plan_orders and not latched and not halt_reason:
            for order in plan_orders:
                bar = history.bar_on(order.symbol, e)
                if bar is None or bar.bar_class != "regular" or bar.open is None:
                    unfilled.append({"day": e.isoformat(), "symbol": order.symbol,
                                     "side": order.side, "qty": str(order.qty),
                                     "reason": bar.bar_class if bar else "no_bar"})
                    continue
                price = fill_price(bar.open, order.side, cost_per_side)
                value = order.qty * price
                costs_paid += abs(value - order.qty * bar.open)
                if order.side == "buy":
                    positions[order.symbol] = positions.get(order.symbol, ZERO) + order.qty
                    cash -= value
                    day_buys.append((order.qty, value))
                else:
                    positions[order.symbol] = positions.get(order.symbol, ZERO) - order.qty
                    cash += value
                    day_sells.append((order.qty, value))
                trades.append(Fill(e, order.symbol, order.side, order.qty, price, value,
                                   "first_eligible_regular_session_trade_after_submission"))

        # 6. Release receivables due at this open (after the plan).
        still: list[Receivable] = []
        for receivable in receivables:
            if receivable.release_session is not None and receivable.release_session <= e:
                cash += receivable.amount
            else:
                still.append(receivable)
        receivables = still

        # 7. Fees and the funding test.
        day_fees = compute_day_fees(day_buys, day_sells, fees, cost_multiplier)
        cash -= day_fees["total"]
        fees_paid += day_fees["total"]
        funding_failure = state.funding_failure
        if day_buys and not latched:
            obligations = sum((v for _, v in day_buys), ZERO) + day_fees["total"]
            if obligations > spendable:
                funding_failure = FundingRecord(e, obligations, spendable)

        # 8. Close and account check.
        close_marks: dict[str, Decimal] = {}
        for symbol in symbols:
            bar = history.bar_on(symbol, e)
            if bar is not None and bar.valid_close:
                close_marks[symbol] = bar.close
            else:
                mark = _mark_for(history, symbol, d, e, known_only=False)
                if mark is not None:
                    close_marks[symbol] = mark
        # Post deferred receivables due at this close, exactly one time. For a
        # symbol with no valid close on e, the carried mark already reflects the
        # distribution (known_only=False), so the equity counts it one time.
        remaining_deferred: list[Entitlement] = []
        for ent in deferred:
            if ent.ex_date <= e:
                receivables.append(Receivable("dividend", ent.symbol, ent.amount, ent.ex_date,
                                               _release_session(calendar, ent.pay_date) if ent.pay_date else None))
            else:
                remaining_deferred.append(ent)
        deferred = remaining_deferred
        equity = _equity(cash, positions, close_marks, tuple(receivables))
        prior = state.prior_close_equity
        daily_return = equity / prior - ONE if prior > ZERO else ZERO
        peak = max(state.peak_equity, equity)
        kill = state.kill
        if kill is None:
            account = AccountSnapshot(equity, cash, prior, "active", False, _noon(e))
            report = check_account(account, state.peak_equity, limits)
            if not report.passed:
                breach = report.breaches[0]
                kill = KillRecord(e, breach.rule, Decimal(str(breach.observed)) if breach.observed is not None else ZERO)
        gross = sum((positions.get(s, ZERO) * close_marks.get(s, ZERO) for s in symbols), ZERO)
        gross_ratio = gross / equity if equity > ZERO else ZERO
        cash_weight = cash / equity if equity > ZERO else ONE
        if cash < limits.min_cash_buffer * equity:
            buffer_breaches += 1
        if halt_reason:
            halted.append({"day": e.isoformat(), "reason": halt_reason})
        days.append(DayRecord(e, equity, cash, daily_return, gross_ratio, cash_weight,
                              bool(halt_reason), halt_reason, tuple(sorted(stale))))
        state = BookState(as_of=e, cash=cash, positions=positions, receivables=tuple(receivables),
                          pending=queue, prior_close_equity=equity, peak_equity=peak,
                          kill=kill, funding_failure=funding_failure, deferred=tuple(deferred))

    counters = {
        "rejected_plans": len(rejected),
        "halted_sessions": len(halted),
        "unfilled_orders": len(unfilled),
        "cash_buffer_breaches": buffer_breaches,
        "trades": len(trades),
        "kill_halted_sessions": sum(1 for h in halted if h["reason"] == "kill_latched"),
        "funding_halted_sessions": sum(1 for h in halted if h["reason"] == "funding_latched"),
    }
    return BacktestResult(tuple(days), tuple(trades), tuple(rejected), tuple(halted), tuple(unfilled),
                          state.kill, state.funding_failure, state, counters, fees_paid, costs_paid, {})


def _mark_for(history: History, symbol: str, decision: date | None, execution: date,
              *, known_only: bool) -> Decimal | None:
    if decision is None:
        return None
    return carried_mark(history.bars_of(symbol), history.dividends.get(symbol, ()),
                        history.splits.get(symbol, ()), execution_session=execution,
                        decision_session=decision, known_only=known_only)


def _noon(day: date):
    from datetime import datetime, timezone
    return datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc)