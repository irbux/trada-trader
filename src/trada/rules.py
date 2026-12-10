"""Hard rules layer. Pure functions, no I/O.

The layer trusts nothing upstream. It computes every notional and every weight
again from the orders, the account snapshot, the broker positions, the prices
and the limits. It accepts or rejects a plan. It never clips.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence

from trada.config import Limits
from trada.fees import buy_fees
from trada.models import AccountSnapshot, Breach, OrderIntent, Position, RuleReport
from trada.prereg import Fees

ZERO = Decimal(0)


@dataclass(frozen=True)
class FundingInputs:
    """The R12 funding inputs (design A.3, C.3). The reserved marks already carry
    the buy reserve; in paper they come from the converted broker marks."""

    spendable_cash: Decimal
    reserved_marks: Mapping[str, Decimal]
    cost_per_side: Decimal
    fee_model: Fees
    cost_multiplier: Decimal = Decimal(1)


def _order_price(order: OrderIntent, prices: Mapping[str, Decimal]) -> Decimal | None:
    price = prices.get(order.symbol)
    if price is None:
        return None
    if order.order_type == "limit" and order.limit_price is not None and order.side == "buy":
        # A buy limit can fill up to its limit price: use the higher price.
        return max(price, order.limit_price)
    return price


def check_plan(orders: Sequence[OrderIntent], account: AccountSnapshot,
               positions: Mapping[str, Position], prices: Mapping[str, Decimal],
               limits: Limits, funding: FundingInputs | None = None,
               registered: bool = False) -> RuleReport:
    """Evaluate R1 to R12 and collect every breach. Any breach rejects the plan.
    R12 runs for a plan with at least one buy when funding is given. A registered
    (research) buy also requires complete funding inputs: no funding object rejects
    the plan (R8/S8)."""
    breaches: list[Breach] = []
    equity = account.equity

    # R10: quantity > 0, a price for each symbol, one order per symbol.
    counts = Counter(order.symbol for order in orders)
    for symbol, count in sorted(counts.items()):
        if count > 1:
            breaches.append(Breach("R10", "one_order_per_symbol", "plan", symbol, count, 1))
    priced: list[tuple[OrderIntent, Decimal]] = []
    for order in orders:
        if not order.qty > ZERO:
            breaches.append(Breach("R10", "positive_quantity", "order", order.symbol, order.qty, "> 0"))
        if order.side not in ("buy", "sell"):
            breaches.append(Breach("R10", "known_side", "order", order.symbol, order.side, ["buy", "sell"]))
        price = _order_price(order, prices)
        if price is None or not price > ZERO:
            breaches.append(Breach("R10", "price_available", "order", order.symbol, price, "> 0"))
        else:
            priced.append((order, price))

    # R1, R2: allowed symbols and order types.
    for order in orders:
        if order.symbol not in limits.allowed_symbols:
            breaches.append(Breach("R1", "allowed_symbols", "order", order.symbol, order.symbol,
                                   list(limits.allowed_symbols)))
        if order.order_type not in limits.allowed_order_types:
            breaches.append(Breach("R2", "allowed_order_types", "order", order.symbol,
                                   order.order_type, list(limits.allowed_order_types)))

    # R3: notional per order.
    notionals: dict[int, Decimal] = {}
    for order, price in priced:
        notional = abs(order.qty) * price
        notionals[id(order)] = notional
        if notional > limits.max_order_notional:
            breaches.append(Breach("R3", "max_order_notional", "order", order.symbol, notional,
                                   limits.max_order_notional))

    # R4: number of orders.
    if len(orders) > limits.max_orders_per_session:
        breaches.append(Breach("R4", "max_orders_per_session", "plan", None, len(orders),
                               limits.max_orders_per_session))

    # R9: no short position.
    held = {symbol: pos.qty for symbol, pos in positions.items()}
    for order in orders:
        if order.side == "sell" and order.qty > held.get(order.symbol, ZERO):
            breaches.append(Breach("R9", "no_short", "order", order.symbol, order.qty,
                                   held.get(order.symbol, ZERO)))

    if not equity > ZERO:
        breaches.append(Breach("R5", "positive_equity", "plan", None, equity, "> 0"))
        return RuleReport(tuple(breaches))

    # R5: turnover.
    turnover = sum(notionals.values(), ZERO) / equity
    if turnover > limits.max_turnover_per_session:
        breaches.append(Breach("R5", "max_turnover_per_session", "plan", None, turnover,
                               limits.max_turnover_per_session))

    # Positions and cash after the plan.
    after = dict(held)
    cash_after = account.cash
    has_buy = False
    for order, price in priced:
        if order.side == "buy":
            has_buy = True
            after[order.symbol] = after.get(order.symbol, ZERO) + order.qty
            cash_after -= notionals[id(order)]
        elif order.side == "sell":
            after[order.symbol] = after.get(order.symbol, ZERO) - order.qty
            cash_after += notionals[id(order)]
    if any(order.side == "buy" for order in orders):
        has_buy = True

    def value_of(symbol: str, qty: Decimal) -> Decimal | None:
        price = prices.get(symbol)
        if price is None and symbol in positions:
            price = positions[symbol].price
        if price is None:
            return None
        return qty * price

    # R6: weight per symbol with a buy order.
    for order, _price in priced:
        if order.side != "buy":
            continue
        value = value_of(order.symbol, after.get(order.symbol, ZERO))
        if value is None:
            continue
        weight = value / equity
        if weight > limits.max_weight_per_symbol:
            breaches.append(Breach("R6", "max_weight_per_symbol", "order", order.symbol, weight,
                                   limits.max_weight_per_symbol))

    if has_buy:
        # R7: gross exposure.
        gross = ZERO
        for symbol, qty in sorted(after.items()):
            value = value_of(symbol, qty)
            if value is None:
                breaches.append(Breach("R7", "price_available", "plan", symbol, None, "> 0"))
                continue
            gross += abs(value)
        gross_ratio = gross / equity
        if gross_ratio > limits.max_gross_exposure:
            breaches.append(Breach("R7", "max_gross_exposure", "plan", None, gross_ratio,
                                   limits.max_gross_exposure))
        # R8: cash buffer.
        cash_ratio = cash_after / equity
        if cash_ratio < limits.min_cash_buffer:
            breaches.append(Breach("R8", "min_cash_buffer", "plan", None, cash_ratio,
                                   limits.min_cash_buffer))

    # R12: buy funding. No planned sale gives a credit. Equality passes. A buy
    # with a missing price or reserved mark rejects the plan (R24/S4). A registered
    # buy with no funding object at all also rejects (R8/S8).
    if has_buy and funding is None and registered:
        breaches.append(Breach("R12", "buy_funding_inputs", "plan", None, None,
                               "funding inputs for each registered buy"))
    if has_buy and funding is not None:
        buy_orders = [o for o in orders if o.side == "buy"]
        exact = ZERO
        buys: list[tuple[Decimal, Decimal]] = []
        incomplete = False
        for order in buy_orders:
            mark = prices.get(order.symbol)
            reserved = funding.reserved_marks.get(order.symbol)
            if mark is None or reserved is None:
                incomplete = True
                continue
            exact += order.qty * reserved * (Decimal(1) + funding.cost_per_side)
            buys.append((order.qty, order.qty * mark))
        if incomplete:
            breaches.append(Breach("R12", "buy_funding_inputs", "plan", None, None,
                                   "a reserved mark for each buy"))
        obligation = exact + buy_fees(buys, funding.fee_model, funding.cost_multiplier)
        budget = funding.spendable_cash - limits.min_cash_buffer * equity
        if obligation > budget:
            breaches.append(Breach("R12", "buy_funding", "plan", None, obligation, budget))

    return RuleReport(tuple(breaches))


def check_account(account: AccountSnapshot, peak_equity: Decimal | None,
                  limits: Limits) -> RuleReport:
    """A1 daily loss and A2 drawdown. A breach must engage the kill switch."""
    breaches: list[Breach] = []
    equity = account.equity

    reference = account.last_close_equity
    if not reference > ZERO:
        breaches.append(Breach("A1", "daily_loss_limit", "account", None, None,
                               limits.daily_loss_limit))
    else:
        loss = (reference - equity) / reference
        if not loss < limits.daily_loss_limit:
            breaches.append(Breach("A1", "daily_loss_limit", "account", None, loss,
                                   limits.daily_loss_limit))

    peak = equity if peak_equity is None else max(peak_equity, equity)
    if not peak > ZERO:
        breaches.append(Breach("A2", "max_drawdown_from_peak", "account", None, None,
                               limits.max_drawdown_from_peak))
    else:
        drawdown = (peak - equity) / peak
        if not drawdown < limits.max_drawdown_from_peak:
            breaches.append(Breach("A2", "max_drawdown_from_peak", "account", None, drawdown,
                                   limits.max_drawdown_from_peak))
    return RuleReport(tuple(breaches))
