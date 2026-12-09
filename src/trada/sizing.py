"""The sizing step: ``size_plan`` and ``cut_to_book`` (design C.3, A.3, A.12).

Both are pure functions. The session runner and the backtest engine call the same
``size_plan``. It builds one checked plan with the sells and the buys of the
session, from the carried marks and the confirmed book. A buy is funded only from
cash confirmed before the submission; the proceeds of a sell of this plan fund no
buy. ``rules.py`` stays reject-only; this step does the cutting.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, ROUND_FLOOR
from typing import Mapping

from trada.config import Limits
from trada.fees import buy_fees
from trada.models import AccountSnapshot, OrderIntent
from trada.prereg import Fees, Sizing

ZERO = Decimal(0)
ONE = Decimal(1)


@dataclass(frozen=True)
class PendingIntent:
    symbol: str
    side: str
    qty: Decimal
    reserved_cost: Decimal


@dataclass(frozen=True)
class Adjustment:
    limit: str
    symbol: str | None
    before: Decimal | None
    after: Decimal | None
    reason: str


@dataclass(frozen=True)
class SizingResult:
    orders: tuple[OrderIntent, ...] = ()
    sized_weights: Mapping[str, Decimal] = field(default_factory=dict)
    adjustments: tuple[Adjustment, ...] = ()
    infeasible: bool = False
    reason: str = ""


def floor_step(value: Decimal, step: Decimal) -> Decimal:
    if value <= ZERO:
        return ZERO
    return (value / step).to_integral_value(rounding=ROUND_FLOOR) * step


def capped_scaled_target(weights: Mapping[str, Decimal], limits: Limits,
                         headroom: Decimal) -> dict[str, Decimal]:
    """Step 1: cap each weight, then scale all by one factor (C.3)."""
    cap = limits.max_weight_per_symbol * (ONE - headroom)
    capped = {s: min(w, cap) for s, w in weights.items()}
    total = sum(capped.values(), ZERO)
    limit_sum = min(limits.max_gross_exposure, ONE - limits.min_cash_buffer) - headroom
    if total > limit_sum and total > ZERO:
        factor = limit_sum / total
        capped = {s: w * factor for s, w in capped.items()}
    return capped


def _held_with_pending(positions: Mapping[str, Decimal],
                       pending: tuple[PendingIntent, ...]) -> dict[str, Decimal]:
    held = dict(positions)
    for intent in pending:
        delta = intent.qty if intent.side == "buy" else -intent.qty
        held[intent.symbol] = held.get(intent.symbol, ZERO) + delta
    return held


def _pending_commitments(pending: tuple[PendingIntent, ...]) -> Decimal:
    return sum((p.reserved_cost for p in pending if p.side == "buy"), ZERO)


def _order(symbol: str, side: str, qty: Decimal, mark: Decimal, order_type: str,
           time_in_force: str) -> OrderIntent:
    return OrderIntent(symbol, side, qty, order_type, time_in_force, None, mark)


def _notional(orders: tuple[OrderIntent, ...], marks: Mapping[str, Decimal]) -> Decimal:
    return sum((o.qty * marks[o.symbol] for o in orders), ZERO)


def _cash_after(spendable: Decimal, orders: list[OrderIntent],
                marks: Mapping[str, Decimal]) -> Decimal:
    """The confirmed cash after the permitted orders at their marks (sells add, buys
    subtract). The cash-buffer feasibility is evaluated on this final book."""
    cash = spendable
    for order in orders:
        value = order.qty * marks[order.symbol]
        cash += value if order.side == "sell" else -value
    return cash


def _round_drop(orders: list[OrderIntent], marks: Mapping[str, Decimal],
                positions: Mapping[str, Decimal], sizing: Sizing,
                adjustments: list[Adjustment]) -> list[OrderIntent]:
    """Step 11: round down to the step, drop zero and below-minimum orders. A sale
    that makes a position flat is kept, also below the minimum, at the exact qty."""
    out: list[OrderIntent] = []
    for order in orders:
        mark = marks[order.symbol]
        qty = floor_step(order.qty, sizing.quantity_step)
        if order.side == "sell":
            held = positions.get(order.symbol, ZERO)
            qty = min(qty, held)
            # A sale that makes the position flat sells the exact decimal quantity,
            # even below the step (a 0.0000005-share close is an eligible request, S9).
            if order.qty >= held and held > ZERO:
                qty = held
                if qty > ZERO:
                    out.append(_order(order.symbol, "sell", qty, mark,
                                      order.order_type, order.time_in_force))
                continue
        if qty <= ZERO:
            continue
        if qty * mark < sizing.min_order_notional_usd:
            adjustments.append(Adjustment("min_order_notional", order.symbol, order.qty, qty,
                                          "below_min_order_notional"))
            continue
        if qty != order.qty:
            adjustments.append(Adjustment("quantity_step", order.symbol, order.qty, qty, "round_down"))
        out.append(_order(order.symbol, order.side, qty, mark, order.order_type, order.time_in_force))
    return out


def _cut_notional(orders: list[OrderIntent], marks: Mapping[str, Decimal], limits: Limits,
                  sizing: Sizing, adjustments: list[Adjustment]) -> list[OrderIntent]:
    cap = limits.max_order_notional * (ONE - sizing.headroom)
    out: list[OrderIntent] = []
    for order in orders:
        mark = marks[order.symbol]
        if order.qty * mark > cap:
            new_qty = floor_step(cap / mark, sizing.quantity_step)
            adjustments.append(Adjustment("max_order_notional", order.symbol, order.qty, new_qty,
                                          "order_notional_cap"))
            if new_qty > ZERO:
                out.append(_order(order.symbol, order.side, new_qty, mark,
                                  order.order_type, order.time_in_force))
        else:
            out.append(order)
    return out


def _cut_count(orders: list[OrderIntent], marks: Mapping[str, Decimal], limits: Limits,
               mandatory: set[str], adjustments: list[Adjustment]) -> list[OrderIntent]:
    if len(orders) <= limits.max_orders_per_session:
        return orders

    def priority(order: OrderIntent) -> tuple[int, Decimal, str]:
        if order.side == "sell":
            group = 0 if order.symbol in mandatory else 1
        else:
            group = 2
        return (group, -(order.qty * marks[order.symbol]), order.symbol)

    ranked = sorted(orders, key=priority)
    kept = ranked[:limits.max_orders_per_session]
    for order in ranked[limits.max_orders_per_session:]:
        adjustments.append(Adjustment("max_orders_per_session", order.symbol, order.qty, ZERO,
                                      "order_count_cap"))
    return kept


def _cut_turnover(orders: list[OrderIntent], marks: Mapping[str, Decimal], equity: Decimal,
                  limits: Limits, sizing: Sizing, positions: Mapping[str, Decimal],
                  adjustments: list[Adjustment]) -> list[OrderIntent]:
    cap = limits.max_turnover_per_session * (ONE - sizing.headroom)
    total = _notional(tuple(orders), marks) / equity
    if total <= cap:
        return orders
    sells = [o for o in orders if o.side == "sell"]
    buys = [o for o in orders if o.side == "buy"]
    sell_value = _notional(tuple(sells), marks)
    if sell_value / equity > cap:
        factor = (cap * equity) / sell_value if sell_value > ZERO else ZERO
        new_sells = [_order(o.symbol, "sell", floor_step(o.qty * factor, sizing.quantity_step),
                            marks[o.symbol], o.order_type, o.time_in_force) for o in sells]
        adjustments.append(Adjustment("max_turnover_per_session", None, total, cap, "scale_sells_drop_buys"))
        return _round_drop([o for o in new_sells if o.qty > ZERO], marks, positions, sizing, adjustments)
    buy_value = _notional(tuple(buys), marks)
    room = cap * equity - sell_value
    factor = room / buy_value if buy_value > ZERO else ZERO
    new_buys = [_order(o.symbol, "buy", floor_step(o.qty * factor, sizing.quantity_step),
                       marks[o.symbol], o.order_type, o.time_in_force) for o in buys]
    adjustments.append(Adjustment("max_turnover_per_session", None, total, cap, "scale_buys"))
    return _round_drop(sells + [o for o in new_buys if o.qty > ZERO], marks, positions, sizing, adjustments)


def _cut_cash(orders: list[OrderIntent], marks: Mapping[str, Decimal], equity: Decimal,
              spendable: Decimal, limits: Limits, sizing: Sizing, cost_per_side: Decimal,
              fees: Fees, multiplier: Decimal, positions: Mapping[str, Decimal],
              adjustments: list[Adjustment]) -> list[OrderIntent]:
    """Step 10: scale the buys by one factor so the R12 cost fits the budget."""
    sells = [o for o in orders if o.side == "sell"]
    buys = [o for o in orders if o.side == "buy"]
    if not buys:
        return orders
    budget = spendable - (limits.min_cash_buffer + sizing.headroom) * equity
    reserve = limits.buy_reserve

    def reserved_cost(buy_orders: list[OrderIntent]) -> Decimal:
        exact = sum((o.qty * marks[o.symbol] * (ONE + reserve) * (ONE + cost_per_side)
                     for o in buy_orders), ZERO)
        fee = buy_fees([(o.qty, o.qty * marks[o.symbol]) for o in buy_orders], fees, multiplier)
        return exact + fee

    if reserved_cost(buys) <= budget:
        return orders
    if budget <= ZERO:
        adjustments.append(Adjustment("buy_funding", None, _notional(tuple(buys), marks), ZERO,
                                      "cash_cut_all_buys"))
        return sells
    factor = budget / reserved_cost(buys)
    for _ in range(12):
        new_buys = [_order(o.symbol, "buy", floor_step(o.qty * factor, sizing.quantity_step),
                           marks[o.symbol], o.order_type, o.time_in_force) for o in buys]
        new_buys = [o for o in new_buys if o.qty > ZERO]
        if reserved_cost(new_buys) <= budget:
            break
        factor *= Decimal("0.99")
    adjustments.append(Adjustment("buy_funding", None, _notional(tuple(buys), marks),
                                  _notional(tuple(new_buys), marks), "cash_cut"))
    return _round_drop(sells + new_buys, marks, positions, sizing, adjustments)


def _reference_plan(target: Mapping[str, Decimal], marks: Mapping[str, Decimal],
                    positions: Mapping[str, Decimal], held: Mapping[str, Decimal],
                    equity: Decimal, spendable: Decimal, limits: Limits, sizing: Sizing,
                    stale: frozenset[str], cost_per_side: Decimal, fees: Fees, multiplier: Decimal,
                    order_type: str, time_in_force: str) -> SizingResult:
    adjustments: list[Adjustment] = []
    # Step 1: the capped, scaled target drives every drift and mandatory decision
    # (C.3, R11/S7). The raw input weight is never used directly for sizing.
    capped = capped_scaled_target(target, limits, sizing.headroom)
    gross = sum((held.get(s, ZERO) * marks.get(s, ZERO) for s in held), ZERO) / equity if equity > ZERO else ZERO
    cash_ratio = spendable / equity if equity > ZERO else ZERO
    portfolio_mandatory = gross > limits.max_gross_exposure or cash_ratio < limits.min_cash_buffer

    intended_buys: set[str] = set()
    desired: dict[str, Decimal] = {}
    mandatory: set[str] = set()
    for symbol, target_weight in capped.items():
        mark = marks.get(symbol)
        held_qty = held.get(symbol, ZERO)
        if mark is None or mark <= ZERO:
            # A stale target the book does not hold is still an intended buy: it
            # blocks all buys even though it cannot be sized without a mark (R8/S8).
            if symbol in stale and target_weight > ZERO and held_qty <= ZERO:
                intended_buys.add(symbol)
            continue
        target_qty = floor_step(target_weight * equity / mark, sizing.quantity_step)
        current_weight = held_qty * mark / equity if equity > ZERO else ZERO
        zero_target = target_weight == ZERO and positions.get(symbol, ZERO) > ZERO
        above_cap = current_weight > limits.max_weight_per_symbol
        drift = abs(current_weight - target_weight) >= sizing.rebalance_band
        forced_sell = portfolio_mandatory and current_weight > target_weight
        if zero_target or above_cap or drift or forced_sell:
            delta = target_qty - held_qty
            desired[symbol] = delta
            if delta < ZERO:
                mandatory.add(symbol)
            elif delta > ZERO:
                intended_buys.add(symbol)

    stale_held = any(held.get(s, ZERO) > ZERO for s in stale)
    stale_buy = any(s in stale for s in intended_buys)
    block_buys = stale_held or stale_buy

    orders: list[OrderIntent] = []
    for symbol, delta in desired.items():
        if symbol in stale:
            continue
        mark = marks[symbol]
        if delta > ZERO:
            if block_buys:
                adjustments.append(Adjustment("stale_mark", symbol, delta, ZERO, "no_buy_on_stale"))
                continue
            orders.append(_order(symbol, "buy", delta, mark, order_type, time_in_force))
        elif delta < ZERO:
            sell_qty = min(-delta, positions.get(symbol, ZERO))
            if sell_qty > ZERO:
                orders.append(_order(symbol, "sell", sell_qty, mark, order_type, time_in_force))

    orders = _round_drop(orders, marks, positions, sizing, adjustments)
    orders = _cut_notional(orders, marks, limits, sizing, adjustments)
    orders = _cut_count(orders, marks, limits, mandatory, adjustments)
    orders = _cut_turnover(orders, marks, equity, limits, sizing, positions, adjustments)
    orders = _cut_cash(orders, marks, equity, spendable, limits, sizing, cost_per_side, fees,
                       multiplier, positions, adjustments)
    orders = _round_drop(orders, marks, positions, sizing, adjustments)

    sized_weights = _book_weights(capped, held, marks, orders, equity)
    infeasible, reason = _infeasible(capped, sized_weights, marks, held, stale, limits, equity,
                                     cash_after=_cash_after(spendable, orders, marks))
    return SizingResult(tuple(orders), sized_weights, tuple(adjustments), infeasible, reason)


def _book_weights(target: Mapping[str, Decimal], held: Mapping[str, Decimal],
                  marks: Mapping[str, Decimal], orders: list[OrderIntent],
                  equity: Decimal) -> dict[str, Decimal]:
    """The weights of the book after the real orders (positions plus pending)."""
    after = dict(held)
    for order in orders:
        delta = order.qty if order.side == "buy" else -order.qty
        after[order.symbol] = after.get(order.symbol, ZERO) + delta
    symbols = set(target) | set(after)
    return {s: (after.get(s, ZERO) * marks.get(s, ZERO) / equity if equity > ZERO else ZERO)
            for s in symbols}


def _infeasible(target: Mapping[str, Decimal], sized_weights: Mapping[str, Decimal],
                marks: Mapping[str, Decimal], held: Mapping[str, Decimal],
                stale: frozenset[str], limits: Limits, equity: Decimal,
                blocked: Mapping[str, str] | None = None,
                cash_after: Decimal | None = None) -> tuple[bool, str]:
    """A hard limit is breached and the breaching holding cannot be sold (C.3 step 12).

    A holding above the cap is unsellable when it is stale, has no mark, or is
    blocked by order form: a blocked sale at a valid mark still leaves the book
    above the cap, so the plan is infeasible (R13/S9). The cash buffer is evaluated
    on the final permitted book: a holding above its target that cannot be sold
    leaves the required buffer impossible (SME blocker 5)."""
    if equity <= ZERO:
        return False, ""
    blocked = blocked or {}
    for symbol, weight in sized_weights.items():
        if weight > limits.max_weight_per_symbol:
            if symbol in stale or marks.get(symbol) is None or symbol in blocked:
                return True, "weight_cap_unsellable_holding"
    gross = sum(sized_weights.values(), ZERO)
    if gross > limits.max_gross_exposure:
        if any(s in stale for s in sized_weights if sized_weights[s] > target.get(s, ZERO)):
            return True, "gross_exposure_stale_holding"
    if cash_after is not None and cash_after < limits.min_cash_buffer * equity:
        for symbol, weight in sized_weights.items():
            if weight > target.get(symbol, ZERO) and (
                    symbol in stale or marks.get(symbol) is None or symbol in blocked):
                return True, "cash_buffer_unsellable_holding"
    return False, ""


def size_plan(*, session_date: date, target_weights: Mapping[str, Decimal],
              marks: Mapping[str, Decimal], stale: frozenset[str], blocked: Mapping[str, str],
              account: AccountSnapshot, positions: Mapping[str, Decimal],
              pending: tuple[PendingIntent, ...], limits: Limits, sizing: Sizing,
              share_mode: str, cost_per_side: Decimal, fee_model: Fees,
              order_type: str, time_in_force: str, limits_hash: str,
              cost_multiplier: Decimal = ONE) -> SizingResult:
    """One checked plan for the session (C.3). ``blocked`` maps a symbol to the
    permitted order form: ``none`` or ``whole``. The engine gives an empty map."""
    held = _held_with_pending(positions, pending)
    spendable = account.cash - _pending_commitments(pending)
    reference = _reference_plan(target_weights, marks, positions, held, account.equity, spendable,
                                limits, sizing, stale, cost_per_side, fee_model, cost_multiplier,
                                order_type, time_in_force)
    if not blocked:
        return reference

    # Blocked symbols (A.12 rule 8): keep the reference quantities, remove blocked
    # buys, leave out a sale that only the block would cause, and take the whole
    # part of a blocked sale after the turnover scaling. No other order grows.
    adjustments = list(reference.adjustments)
    kept: list[OrderIntent] = []
    for order in reference.orders:
        form = blocked.get(order.symbol)
        if form is None:
            kept.append(order)
            continue
        if order.side == "buy":
            adjustments.append(Adjustment("not_tradable_in_mode", order.symbol, order.qty, ZERO,
                                          "blocked_buy"))
            continue
        # A sale of a blocked symbol that the reference plan holds.
        if form == "none":
            adjustments.append(Adjustment("sale_blocked", order.symbol, order.qty, ZERO, "no_permitted_form"))
            continue
        whole = floor_step(order.qty, ONE)
        if whole <= ZERO:
            adjustments.append(Adjustment("sale_blocked", order.symbol, order.qty, ZERO, "no_whole_part"))
            continue
        if whole != order.qty:
            adjustments.append(Adjustment("sale_blocked", order.symbol, order.qty, whole, "whole_part_only"))
        kept.append(_order(order.symbol, "sell", whole, marks[order.symbol], order_type, time_in_force))
    # Re-run the limit steps on the real orders; a buy can only be cut. The
    # proceeds and exposure reduction of a blocked sale give no credit (A.12).
    kept = _cut_turnover(kept, marks, account.equity, limits, sizing, positions, adjustments)
    kept = _cut_cash(kept, marks, account.equity, spendable, limits, sizing, cost_per_side,
                     fee_model, cost_multiplier, positions, adjustments)
    kept = _round_drop(kept, marks, positions, sizing, adjustments)
    capped = capped_scaled_target(target_weights, limits, sizing.headroom)
    # C.3 step 7 and A.3: the trace holds the foregone target weight, the confirmed
    # cash, the spendable cash and the final permitted holding at its mark, as
    # separate values (SME blocker 5, S4).
    adjustments.append(Adjustment("confirmed_cash", None, account.cash, account.cash,
                                  "confirmed_cash"))
    adjustments.append(Adjustment("spendable_cash", None, spendable, spendable, "spendable_cash"))
    final_held = dict(held)
    for order in kept:
        delta = order.qty if order.side == "buy" else -order.qty
        final_held[order.symbol] = final_held.get(order.symbol, ZERO) + delta
    for symbol in blocked:
        if capped.get(symbol, ZERO) > ZERO:
            adjustments.append(Adjustment("cash_slot", symbol, capped[symbol], ZERO,
                                          "foregone_target_weight"))
        residual_value = final_held.get(symbol, ZERO) * marks.get(symbol, ZERO)
        if residual_value > ZERO:
            adjustments.append(Adjustment("marked_residual", symbol, residual_value, residual_value,
                                          "marked_residual_holding"))
    sized_weights = _book_weights(capped, held, marks, kept, account.equity)
    infeasible, reason = _infeasible(capped, sized_weights, marks, held, stale, limits,
                                     account.equity, blocked, _cash_after(spendable, kept, marks))
    return SizingResult(tuple(kept), sized_weights, tuple(adjustments), infeasible, reason)


def cut_to_book(*, queued: tuple[PendingIntent, ...], marks: Mapping[str, Decimal],
              stale: frozenset[str], account: AccountSnapshot, positions: Mapping[str, Decimal],
              limits: Limits, sizing: Sizing, fee_model: Fees, cost_per_side: Decimal,
              order_type: str, time_in_force: str, cost_multiplier: Decimal = ONE) -> SizingResult:
    """The delay run (1, 1): cut the queued ceilings to the current book and marks.
    A quantity can only go down; no step creates an order the decision did not have."""
    adjustments: list[Adjustment] = []
    orders: list[OrderIntent] = []
    for intent in queued:
        if intent.symbol in stale:
            adjustments.append(Adjustment("stale_mark", intent.symbol, intent.qty, ZERO, "queued_stale"))
            continue
        mark = marks.get(intent.symbol)
        if mark is None or mark <= ZERO:
            continue
        qty = intent.qty
        full_close = False
        if intent.side == "sell":
            held = positions.get(intent.symbol, ZERO)
            qty = min(qty, held)
            # The exact full-close exception survives the delay: a queued intent that
            # covers the whole holding sells the exact decimal quantity, also below
            # the step, subject to the current holding (C.3 step 11, SME blocker 6).
            full_close = intent.qty >= held and held > ZERO
        if not full_close:
            qty = floor_step(qty, sizing.quantity_step)
        if qty <= ZERO:
            continue
        if qty != intent.qty:
            adjustments.append(Adjustment("cut_to_book", intent.symbol, intent.qty, qty, "queued_ceiling"))
        orders.append(_order(intent.symbol, intent.side, qty, mark, order_type, time_in_force))
    # The global stale-buy rule evaluates the ORIGINAL queue: a stale intended buy
    # blocks all buys even though that stale intent is itself dropped (C.5, R8/S8).
    stale_held = any(positions.get(s, ZERO) > ZERO for s in stale)
    stale_buy = any(p.side == "buy" and p.symbol in stale for p in queued)
    if stale_held or stale_buy:
        kept_orders = []
        for o in orders:
            if o.side == "buy":
                adjustments.append(Adjustment("stale_mark", o.symbol, o.qty, ZERO, "no_buy_on_stale"))
            else:
                kept_orders.append(o)
        orders = kept_orders
    spendable = account.cash
    orders = _cut_notional(orders, marks, limits, sizing, adjustments)
    orders = _cut_turnover(orders, marks, account.equity, limits, sizing, positions, adjustments)
    orders = _cut_cash(orders, marks, account.equity, spendable, limits, sizing, cost_per_side,
                       fee_model, cost_multiplier, positions, adjustments)
    orders = _round_drop(orders, marks, positions, sizing, adjustments)
    return SizingResult(tuple(orders), {}, tuple(adjustments), False, "")