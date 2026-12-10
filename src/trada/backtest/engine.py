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
from trada.data.events import Dividend, Split, is_known_before_open, split_factor_on
from trada.fees import buy_fees, compute_day_fees, fill_price
from trada.models import AccountSnapshot, Position
from trada.prereg import Fees, Prereg, Sizing
from trada.rules import FundingInputs, check_account, check_plan
from trada.sizing import PendingIntent, SizingResult, cut_to_book, floor_step, size_plan
from trada.strategy.base import MissingAnchorError, compute_weights, get_strategy

ZERO = Decimal(0)
ONE = Decimal(1)
CENT = Decimal("0.01")
VALID_PAIRS = frozenset({(1, 0), (2, 0), (1, 1)})
KILL_REASONS = frozenset({"kill_latched", "A1", "A2", "daily_loss_limit", "max_drawdown_from_peak"})
FUNDING_REASONS = frozenset({"funding_latched", "funding_failure"})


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
    posting_session: date | None
    kind: str = "dividend"
    residual_qty: Decimal = ZERO
    frozen_residual: Decimal = ZERO
    rate: Decimal = ZERO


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
    active_target: Mapping[str, Decimal] | None = None
    # Released liquidation proceeds stay in cash but are not spendable until the next
    # scheduled allocation (A.2, F-2).
    locked_cash: Decimal = ZERO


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
    turnover: Decimal = ZERO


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
    the start, and not before the common warm-up of the registered grid ends.
    """
    calendar = history.calendar
    strategy = get_strategy(prereg.raw["strategy"]["name"])
    sessions = calendar.sessions_between(spec.start, spec.end)
    if not sessions:
        raise BacktestError("the run range has no session")
    first_month_start = next((d for d in sessions if calendar.is_month_start(d)), sessions[0])
    first_decision = calendar.session_before(first_month_start)
    warmup_end = _warmup_end(calendar, history.start, max_lookback)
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
        view = history.as_of(day, prereg.symbols, for_session=next_session)
        try:
            weights = compute_weights(strategy, view, next_session, params)
        except MissingAnchorError as exc:
            raise BacktestError(str(exc)) from exc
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


def _notice_close_session(calendar: ExchangeCalendar, announced_on: date,
                          evidence_kind: str | None, announced_at) -> date | None:
    """The first session at whose close a notice was available (A.8, R6/S4).

    A notice on a session day is available at that close, unless it is timed at or
    after the exchange close, in which case the next session is the first close. A
    notice on a non-session day (a weekend or holiday) is available at the next
    session's close. A Saturday notice therefore posts on Monday, not Friday.
    """
    if calendar.is_session_day(announced_on):
        if (evidence_kind == "date_time" and announced_at is not None
                and announced_at >= calendar.close_time(announced_on)):
            return calendar.session_after(announced_on)
        return announced_on
    return calendar.session_after(announced_on)


def _posting_session(calendar: ExchangeCalendar, div: Dividend) -> date | None:
    """The session at whose close a distribution is posted (A.8, R1, R6/S4, Q-A).

    A distribution known before the open of its ex-date is posted before that
    session's submission (posting = ex-date). An unannounced one is posted at the
    close of its ex-date. A later notice posts at the first close at which it was
    available, never at a session before the notice. A notice beyond the calendar
    gives no posting session: the claim never posts within the run.
    """
    d = calendar.session_before(div.ex_date)
    if d is not None and is_known_before_open(div.announced_on, div.evidence_kind, d,
                                              div.announced_at, calendar.close_time(d)):
        return div.ex_date
    if div.announced_on is None:
        return div.ex_date
    notice_close = _notice_close_session(calendar, div.announced_on, div.evidence_kind,
                                         div.announced_at)
    if notice_close is None:
        return None
    return max(notice_close, div.ex_date)


def _settlement_posting_session(calendar: ExchangeCalendar, split, ex_date: date) -> date | None:
    """The first close at which a cash-in-lieu settlement notice was available (R7/S5,
    Q-A). No notice date, or a notice beyond the calendar, gives no posting session:
    the claim never posts in the run and the residual stays an asset at its mark.
    There is no fallback to the ex-date."""
    if split.cash_in_lieu_announced_on is None:
        return None
    notice_close = _notice_close_session(calendar, split.cash_in_lieu_announced_on,
                                         split.cash_in_lieu_evidence_kind,
                                         split.cash_in_lieu_announced_at)
    return max(notice_close, ex_date) if notice_close is not None else None


def _pending_with_fees(orders, marks, limits, cost_per_side, fees, multiplier) -> tuple:
    """Pending intents whose reserved cost includes the applicable buy fees, so a
    later plan cannot spend cash the due plan has committed to fees (R8/S8). The fee
    is allocated over the actual dollar notionals. The final buy takes any rounding
    remainder, so the reservations sum to the reserved principals plus the exact
    registered buy fee (SME3, N1)."""
    buys = [(o.qty, o.qty * marks[o.symbol]) for o in orders if o.side == "buy"]
    total_fee = buy_fees(buys, fees, multiplier)
    notional = sum((value for _, value in buys), ZERO)
    out = []
    remaining = total_fee
    seen_buys = 0
    for o in orders:
        if o.side != "buy":
            out.append(PendingIntent(o.symbol, o.side, o.qty, ZERO))
            continue
        value = o.qty * marks[o.symbol]
        base = value * (ONE + limits.buy_reserve) * (ONE + cost_per_side)
        seen_buys += 1
        if seen_buys == len(buys):
            part = remaining
        else:
            # Allocate in whole cents, never below 0 and never above the remaining
            # fee; the final buy takes the rest, so the sum is exact (N1, W4).
            share = _round_cent(total_fee * value / notional) if notional > ZERO else ZERO
            part = max(ZERO, min(share, remaining))
            remaining -= part
        out.append(PendingIntent(o.symbol, o.side, o.qty, base + part))
    return tuple(out)


def _run_spec_lookback(prereg: Prereg) -> int:
    """The common warm-up uses the longest lookback of the registered grid (T14)."""
    return max(int(l) for l, _ in prereg.grid_order)


def _warmup_end(calendar: ExchangeCalendar, history_start: date, max_lookback: int) -> date | None:
    """The first month-end close at which the common warm-up is available, counting
    closes up to and including that month-end (A.6, T14). The scored window must
    start at the next session or later, so the warm-up is never scored (W1)."""
    for day in calendar.sessions:
        if calendar.is_month_end(day):
            if len(calendar.sessions_between(history_start, day)) >= max_lookback + 1:
                return day
    return None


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
    max_lookback = _run_spec_lookback(prereg)
    # T14 applies to every run, with or without a supplied state: the common warm-up
    # ends at a month-end close, counting closes up to and including it. The first
    # scored session must be the next session or later, so no warm-up session is scored
    # (A.6, T14, W1, F-3).
    warmup_end = _warmup_end(calendar, history.start, max_lookback)
    first_eligible = calendar.session_after(warmup_end) if warmup_end is not None else None
    if first_eligible is None or spec.start < first_eligible:
        raise BacktestError(
            f"the scored window starts before the common warm-up ends: start {spec.start}, "
            f"first eligible session {first_eligible} (T14)")
    targets = _decision_targets(history, prereg, spec, max_lookback)
    # After the eligibility check passes, an empty target schedule is a valid window
    # that ends before its first monthly rebalance: the book stays in cash (T15, X1).

    if spec.initial_state is not None:
        state = spec.initial_state
        # A supplied or restored state is a continuation: its as-of session must be the
        # last session before the window start. A state dated earlier or later is not a
        # valid continuation (F-3).
        prior_session = calendar.session_before(spec.start)
        if state.as_of != prior_session:
            raise BacktestError(
                f"the supplied book state is dated {state.as_of}, not the session before the "
                f"window start {spec.start} ({prior_session}); it is not a valid continuation (F-3)")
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
    active_target: Mapping[str, Decimal] | None = state.active_target
    posting = {s: {div: _posting_session(calendar, div) for div in history.dividends.get(s, ())}
               for s in symbols}

    sessions = calendar.sessions_between(spec.start, spec.end)
    for e in sessions:
        d = calendar.session_before(e)
        close_d = calendar.close_time(d) if d is not None else None
        positions = dict(state.positions)
        cash = state.cash
        locked_cash = state.locked_cash
        if calendar.is_month_start(e):
            # The scheduled monthly allocation releases the locked liquidation cash (A.2).
            locked_cash = ZERO
        receivables = list(state.receivables)
        deferred = list(state.deferred)
        positions_before = dict(positions)
        latched = state.kill is not None or state.funding_failure is not None
        halt_reason = ""
        kill = state.kill
        funding_failure = state.funding_failure

        # 1. Actions of e: known splits apply to positions and pending; freeze each
        #    entitlement separately and post the known ones (A.8, R1, S5, Q4).
        for symbol in symbols:
            for split in history.splits.get(symbol, ()):
                if split.ex_date != e:
                    continue
                if not is_known_before_open(split.announced_on, split.evidence_kind, d,
                                            split.announced_at, close_d):
                    raise BacktestError(f"{symbol}: split on {e} is not known before the open")
                factor = split.factor
                new_qty = positions.get(symbol, ZERO) * factor
                # Positions keep exact decimal quantities in both modes (Q4, S8).
                positions[symbol] = new_qty
                queue = tuple(PendingIntent(p.symbol, p.side, p.qty * factor, p.reserved_cost)
                              if p.symbol == symbol else p for p in queue)
                # A later split carries a frozen settlement residual on the new share
                # basis like any shares; the claim amount stays fixed (Q-B).
                deferred = [replace(ent, residual_qty=ent.residual_qty * factor)
                            if ent.symbol == symbol and ent.kind == "cash_in_lieu" else ent
                            for ent in deferred]
                if split.has_documented_settlement:
                    if split.cash_in_lieu_announced_on is None:
                        raise BacktestError(
                            f"{symbol}: cash-in-lieu settlement on {e} has no notice date; "
                            "missing terms block the run (Q-A)")
                    rounded = floor_step(new_qty, sizing.quantity_step)
                    residual = new_qty - rounded
                    if residual > ZERO:
                        # cash_in_lieu_amount is a rate: USD per new share of this event.
                        # The claim is the frozen residual times the rate, half up to the
                        # cent; a later split never changes the claim (Q-B).
                        claim = _round_cent(residual * split.cash_in_lieu_amount)
                        settle_known = is_known_before_open(split.cash_in_lieu_announced_on,
                                                            split.cash_in_lieu_evidence_kind, d,
                                                            split.cash_in_lieu_announced_at, close_d)
                        if settle_known:
                            positions[symbol] = rounded
                            receivables.append(Receivable("cash_in_lieu", symbol, claim, e,
                                                          _release_session(calendar, split.cash_in_lieu_pay_date)))
                        else:
                            # The residual stays in the position as shares until the
                            # posting; a notice beyond the calendar never posts (Q-A).
                            settle_ps = _settlement_posting_session(calendar, split, e)
                            deferred.append(Entitlement(symbol, claim, e, split.cash_in_lieu_pay_date,
                                                        settle_ps, kind="cash_in_lieu", residual_qty=residual,
                                                        frozen_residual=residual,
                                                        rate=split.cash_in_lieu_amount))
            for div in history.dividends.get(symbol, ()):
                if div.ex_date != e:
                    continue
                dist = div.amount * split_factor_on(history.splits.get(symbol, ()), e)
                amount = _round_cent(positions_before.get(symbol, ZERO) * dist)
                if amount <= ZERO:
                    continue
                ps = posting[symbol][div]
                if ps is not None and ps <= e and is_known_before_open(div.announced_on, div.evidence_kind, d,
                                                    div.announced_at, close_d):
                    receivables.append(Receivable("dividend", symbol, amount, e,
                                                 _release_session(calendar, div.pay_date) if div.pay_date else None))
                else:
                    deferred.append(Entitlement(symbol, amount, e, div.pay_date, ps))

        # 2. Carried marks for the plan (known terms only, R1/R2).
        marks: dict[str, Decimal] = {}
        stale: set[str] = set()
        for symbol in symbols:
            plan_divs = [dv for dv in history.dividends.get(symbol, ())
                         if (posting[symbol][dv] is not None and posting[symbol][dv] <= (d or e))
                         or (dv.ex_date == e and is_known_before_open(dv.announced_on, dv.evidence_kind,
                                                                      d, dv.announced_at, close_d))]
            mark = _mark_for_divs(history, symbol, plan_divs, d, e, close_time=close_d)
            if mark is not None:
                marks[symbol] = mark
            base = last_valid_close(history.bars_of(symbol), d) if d else None
            if base is None or base.day != d:
                stale.add(symbol)

        plan_orders: tuple = ()
        plan_notional = ZERO
        equity_pre = _equity(cash, positions, marks, tuple(receivables))
        spendable = cash - locked_cash - sum((p.reserved_cost for p in queue if p.side == "buy"), ZERO)
        # The due queue transfers its own reservations once, so the submission's
        # spendable cash is the confirmed cash in the delay run (A.3, R12/S6). Locked
        # liquidation cash is not spendable before the next allocation (A.2, F-2).
        submission_spendable = (cash - locked_cash) if delay == 1 else spendable

        # 3. Pre-submission account check on the carried book (A.7, S15).
        if not latched:
            pre_account = AccountSnapshot(equity_pre, cash, state.prior_close_equity,
                                          "active", False, _noon(e))
            pre_report = check_account(pre_account, state.peak_equity, limits)
            if not pre_report.passed:
                breach = pre_report.breaches[0]
                kill = KillRecord(e, breach.rule,
                                  Decimal(str(breach.observed)) if breach.observed is not None else ZERO)
                latched = True
                halt_reason = breach.rule
                queue = ()

        if latched:
            if not halt_reason:
                halt_reason = "kill_latched" if kill is not None else "funding_latched"
            queue = ()
        else:
            target = _target_for(targets, e)
            if target is not None:
                active_target = target
            account = AccountSnapshot(equity_pre, cash, state.prior_close_equity,
                                      "active", False, _noon(e))
            # R-9: sizing, delayed cutting and funding share one spendable budget
            # (confirmed cash minus locked liquidation cash). Equity uses total cash.
            sizing_account = AccountSnapshot(equity_pre, cash - locked_cash, state.prior_close_equity,
                                             "active", False, _noon(e))
            pos_models = {s: Position(s, q, marks.get(s, ZERO)) for s, q in positions.items()}
            if delay == 1:
                # The due queue takes over its own reservations once: spendable is cash.
                cut = cut_to_book(queued=queue, marks=marks, stale=frozenset(stale),
                                  account=sizing_account, positions=positions, limits=limits,
                                  sizing=sizing, fee_model=fees, cost_per_side=cost_per_side,
                                  order_type="market", time_in_force="day",
                                  cost_multiplier=cost_multiplier)
                plan_orders = cut.orders
                queue = ()
                if plan_orders:
                    reserved = {s: m * (ONE + limits.buy_reserve) for s, m in marks.items()}
                    funding = FundingInputs(cash - locked_cash, reserved, cost_per_side, fees, cost_multiplier)
                    report = check_plan(plan_orders, account, pos_models, marks, limits, funding,
                                        registered=True)
                    if not report.passed:
                        halt_reason = "rejected_plan"
                        rejected.append({"day": e.isoformat(),
                                         "breaches": [b.to_data() for b in report.breaches]})
                        plan_orders = ()
                if active_target is not None and not halt_reason:
                    due_pending = _pending_with_fees(plan_orders, marks, limits, cost_per_side,
                                                     fees, cost_multiplier)
                    nxt = size_plan(session_date=e, target_weights=active_target, marks=marks,
                                    stale=frozenset(stale), blocked={}, account=sizing_account,
                                    positions=positions, pending=due_pending, limits=limits,
                                    sizing=sizing, share_mode=sizing.share_mode,
                                    cost_per_side=cost_per_side, fee_model=fees,
                                    order_type="market", time_in_force="day",
                                    limits_hash="", cost_multiplier=cost_multiplier)
                    if nxt.infeasible:
                        halt_reason = "infeasible_limits"
                        rejected.append({"day": e.isoformat(), "reason": nxt.reason})
                        plan_orders = ()
                    else:
                        queue = _pending_with_fees(nxt.orders, marks, limits, cost_per_side,
                                                   fees, cost_multiplier)
            elif active_target is not None:
                result = size_plan(session_date=e, target_weights=active_target, marks=marks,
                                   stale=frozenset(stale), blocked={}, account=sizing_account,
                                   positions=positions, pending=(), limits=limits, sizing=sizing,
                                   share_mode=sizing.share_mode, cost_per_side=cost_per_side,
                                   fee_model=fees, order_type="market", time_in_force="day",
                                   limits_hash="", cost_multiplier=cost_multiplier)
                if result.infeasible:
                    halt_reason = "infeasible_limits"
                    rejected.append({"day": e.isoformat(), "reason": result.reason})
                else:
                    plan_orders = result.orders
                    reserved = {s: m * (ONE + limits.buy_reserve) for s, m in marks.items()}
                    funding = FundingInputs(spendable, reserved, cost_per_side, fees, cost_multiplier)
                    report = check_plan(plan_orders, account, pos_models, marks, limits, funding,
                                        registered=True)
                    if not report.passed:
                        halt_reason = "rejected_plan"
                        rejected.append({"day": e.isoformat(),
                                         "breaches": [b.to_data() for b in report.breaches]})
                        plan_orders = ()
        if plan_orders and not halt_reason:
            plan_notional = sum((o.qty * marks[o.symbol] for o in plan_orders), ZERO)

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
                if receivable.kind == "termination":
                    # Liquidation proceeds stay in cash, locked until the next scheduled
                    # allocation (A.2, F-2).
                    locked_cash += receivable.amount
            else:
                still.append(receivable)
        receivables = still

        # 7. Fees and the funding test. The reconciliation uses the spendable cash
        # of the submission, with no credit for the sales of e or the release of
        # step 6 (A.3). The due orders took over their own reservations (R12/S6).
        day_fees = compute_day_fees(day_buys, day_sells, fees, cost_multiplier)
        cash -= day_fees["total"]
        fees_paid += day_fees["total"]
        if day_buys and not latched and funding_failure is None:
            obligations = sum((v for _, v in day_buys), ZERO) + day_fees["total"]
            if obligations > submission_spendable:
                funding_failure = FundingRecord(e, obligations, submission_spendable)
                halt_reason = halt_reason or "funding_failure"
                queue = ()

        # 8. Close and account check.
        close_marks: dict[str, Decimal] = {}
        for symbol in symbols:
            bar = history.bar_on(symbol, e)
            if bar is not None and bar.valid_close:
                close_marks[symbol] = bar.close
            else:
                close_divs = [dv for dv in history.dividends.get(symbol, ())
                              if posting[symbol][dv] is not None and posting[symbol][dv] <= e]
                mark = _mark_for_divs(history, symbol, close_divs, d, e, close_time=close_d)
                if mark is not None:
                    close_marks[symbol] = mark
        remaining_deferred: list[Entitlement] = []
        for ent in deferred:
            if ent.posting_session is None or ent.posting_session > e:
                remaining_deferred.append(ent)
                continue
            amount = ent.amount
            if ent.kind == "cash_in_lieu":
                # An intervening sale can have sold part of the residual. Remove only
                # the held part and pay only that part; a sold part already received
                # the market price. The position never goes short (B1, Q-B).
                held = positions.get(ent.symbol, ZERO)
                held_part = min(ent.residual_qty, held)
                if held_part <= ZERO:
                    continue  # nothing held: no claim and no posting of cash
                # Multiply the monetary numerator before dividing by the carried
                # residual, and round the claim once, half up to the cent (W5).
                amount = _round_cent(ent.frozen_residual * ent.rate * held_part
                                     / ent.residual_qty)
                positions[ent.symbol] = held - held_part
            receivables.append(Receivable(ent.kind, ent.symbol, amount, ent.ex_date,
                                         _release_session(calendar, ent.pay_date) if ent.pay_date else None))
        deferred = remaining_deferred
        # A documented termination retires the position at the close of its last bar
        # and posts the proceeds (a per-share rate) as a receivable in equity at that
        # close; it becomes cash at the next regular open (Q-C, A.2). A latched book
        # still posts and values it. Unresolved consideration stops the run.
        for symbol in symbols:
            term = history.terminations.get(symbol)
            if term is None or term.day != e:
                continue
            if term.proceeds is None:
                raise BacktestError(
                    f"{symbol}: termination on {e} has unresolved consideration (no proceeds)")
            value = _round_cent(positions.get(symbol, ZERO) * term.proceeds)
            positions[symbol] = ZERO
            close_marks.pop(symbol, None)
            receivables.append(Receivable("termination", symbol, value, e,
                                         _release_session(calendar, e)))
        equity = _equity(cash, positions, close_marks, tuple(receivables))
        prior = state.prior_close_equity
        daily_return = equity / prior - ONE if prior > ZERO else ZERO
        peak = max(state.peak_equity, equity)
        if kill is None:
            account = AccountSnapshot(equity, cash, prior, "active", False, _noon(e))
            report = check_account(account, state.peak_equity, limits)
            if not report.passed:
                breach = report.breaches[0]
                kill = KillRecord(e, breach.rule, Decimal(str(breach.observed)) if breach.observed is not None else ZERO)
                # The kill takes display precedence on its trigger day, even when a
                # funding failure also latched today; both records are kept (R14/S12).
                halt_reason = breach.rule
                queue = ()
        gross = sum((positions.get(s, ZERO) * close_marks.get(s, ZERO) for s in symbols), ZERO)
        gross_ratio = gross / equity if equity > ZERO else ZERO
        cash_weight = cash / equity if equity > ZERO else ONE
        if cash < limits.min_cash_buffer * equity:
            buffer_breaches += 1
        # R5 turnover: checked notionals at plan marks over pre-submission equity.
        turnover = plan_notional / equity_pre if equity_pre > ZERO else ZERO
        if halt_reason:
            halted.append({"day": e.isoformat(), "reason": halt_reason})
        days.append(DayRecord(e, equity, cash, daily_return, gross_ratio, cash_weight,
                              bool(halt_reason), halt_reason, tuple(sorted(stale)), turnover))
        state = BookState(as_of=e, cash=cash, positions=positions, receivables=tuple(receivables),
                          pending=queue, prior_close_equity=equity, peak_equity=peak,
                          kill=kill, funding_failure=funding_failure, deferred=tuple(deferred),
                          active_target=active_target, locked_cash=locked_cash)

    counters = {
        "rejected_plans": len(rejected),
        "halted_sessions": len(halted),
        "unfilled_orders": len(unfilled),
        "cash_buffer_breaches": buffer_breaches,
        "trades": len(trades),
        "kill_halted_sessions": sum(1 for h in halted if h["reason"] in KILL_REASONS),
        "funding_halted_sessions": sum(1 for h in halted if h["reason"] in FUNDING_REASONS),
    }
    return BacktestResult(tuple(days), tuple(trades), tuple(rejected), tuple(halted), tuple(unfilled),
                          state.kill, state.funding_failure, state, counters, fees_paid, costs_paid, {})


def _mark_for(history: History, symbol: str, decision: date | None, execution: date,
              *, known_only: bool, close_time=None) -> Decimal | None:
    if decision is None:
        return None
    return carried_mark(history.bars_of(symbol), history.dividends.get(symbol, ()),
                        history.splits.get(symbol, ()), execution_session=execution,
                        decision_session=decision, known_only=known_only, close_time=close_time)


def _mark_for_divs(history: History, symbol: str, divs, decision: date | None, execution: date,
                   *, close_time=None) -> Decimal | None:
    if decision is None:
        return None
    return carried_mark(history.bars_of(symbol), tuple(divs),
                        history.splits.get(symbol, ()), execution_session=execution,
                        decision_session=decision, known_only=False, close_time=close_time)


def _noon(day: date):
    from datetime import datetime, timezone
    return datetime(day.year, day.month, day.day, 12, 0, tzinfo=timezone.utc)
