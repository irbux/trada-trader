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
            if qty >= held and held > ZERO:
                qty = held  # a flat sale sells the exact decimal quantity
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
    gross = sum((held.get(s, ZERO) * marks.get(s, ZERO) for s in held), ZERO) / equity if equity > ZERO else ZERO
    cash_ratio = spendable / equity if equity > ZERO else ZERO
    portfolio_mandatory = gross > limits.max_gross_exposure or cash_ratio < limits.min_cash_buffer

    # Stale rule: no order for a stale symbol; a stale held symbol or intended buy blocks all buys.
    intended_buys: set[str] = set()
    desired: dict[str, Decimal] = {}
    mandatory: set[str] = set()
    for symbol, target_weight in target.items():
        mark = marks.get(symbol)
        held_qty = held.get(symbol, ZERO)
        if mark is None or mark <= ZERO:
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

    sized_weights = {s: (held.get(s, ZERO) * marks.get(s, ZERO) / equity if equity > ZERO else ZERO)
                     for s in target}
    for order in orders:
        delta = order.qty if order.side == "buy" else -order.qty
        sized_weights[order.symbol] = (held.get(order.symbol, ZERO) + delta) * marks[order.symbol] / equity

    # Infeasible: a hard limit is breached and the breaching holding cannot be sold.
    final_gross = sum((sized_weights.get(s, ZERO) for s in target), ZERO)
    infeasible = False
    reason = ""
    if final_gross > limits.max_gross_exposure:
        stuck = any(s in stale for s in target if sized_weights.get(s, ZERO) > target[s])
        if stuck:
            infeasible, reason = True, "gross_exposure_stale_holding"
    return SizingResult(tuple(orders), sized_weights, tuple(adjustments), infeasible, reason)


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
    # Re-run the limit steps on the real orders; a buy can only be cut.
    kept = _cut_turnover(kept, marks, account.equity, limits, sizing, positions, adjustments)
    kept = _cut_cash(kept, marks, account.equity, spendable, limits, sizing, cost_per_side,
                     fee_model, cost_multiplier, positions, adjustments)
    kept = _round_drop(kept, marks, positions, sizing, adjustments)
    return SizingResult(tuple(kept), reference.sized_weights, tuple(adjustments),
                        reference.infeasible, reference.reason)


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
        if intent.side == "sell":
            qty = min(qty, positions.get(intent.symbol, ZERO))
        qty = floor_step(qty, sizing.quantity_step)
        if qty <= ZERO:
            continue
        if qty != intent.qty:
            adjustments.append(Adjustment("cut_to_book", intent.symbol, intent.qty, qty, "queued_ceiling"))
        orders.append(_order(intent.symbol, intent.side, qty, mark, order_type, time_in_force))
    held = dict(positions)
    spendable = account.cash
    orders = _cut_notional(orders, marks, limits, sizing, adjustments)
    orders = _cut_turnover(orders, marks, account.equity, limits, sizing, positions, adjustments)
    orders = _cut_cash(orders, marks, account.equity, spendable, limits, sizing, cost_per_side,
                       fee_model, cost_multiplier, positions, adjustments)
    orders = _round_drop(orders, marks, positions, sizing, adjustments)
    return SizingResult(tuple(orders), {}, tuple(adjustments), False, "")