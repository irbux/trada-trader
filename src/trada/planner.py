"""Target weights to an order plan. Pure function, no I/O."""

from __future__ import annotations

from datetime import date
from decimal import ROUND_FLOOR, Decimal
from typing import Mapping

from trada.models import AccountSnapshot, OrderIntent, Plan, Position, Quote, is_valid_symbol

ZERO = Decimal(0)
ONE = Decimal(1)


class PlanError(ValueError):
    """The planner cannot build a plan from its inputs."""


def build_plan(session_date: date, weights: Mapping[str, Decimal], quotes: Mapping[str, Quote],
               account: AccountSnapshot, positions: Mapping[str, Position], order_type: str,
               time_in_force: str, limits_hash: str) -> Plan:
    """Build the plan (design note 9.3). Whole shares only. Sells first, then buys."""
    for symbol, weight in weights.items():
        if not is_valid_symbol(symbol):
            raise PlanError(f"not a valid symbol: {symbol!r}")
        if not isinstance(weight, Decimal) or not weight.is_finite():
            raise PlanError(f"weight for {symbol} is not a decimal number")
        if weight < ZERO:
            raise PlanError(f"weight for {symbol} is negative: {weight}")
    total = sum(weights.values(), ZERO)
    if total > ONE:
        raise PlanError(f"the weight sum is above 1: {total}")
    if order_type != "market":
        raise PlanError(f"the planner builds market orders only, not {order_type!r}")
    equity = account.equity
    if not equity > ZERO:
        raise PlanError(f"equity must be above 0, got {equity}")

    targets: dict[str, Decimal] = {}
    for symbol, weight in weights.items():
        if weight == ZERO:
            targets[symbol] = ZERO
            continue
        quote = quotes.get(symbol)
        if quote is None or not quote.price > ZERO:
            raise PlanError(f"no price for {symbol}")
        targets[symbol] = (weight * equity / quote.price).to_integral_value(rounding=ROUND_FLOOR)
    for symbol in positions:
        targets.setdefault(symbol, ZERO)

    sells: list[OrderIntent] = []
    buys: list[OrderIntent] = []
    for symbol in sorted(targets):
        held = positions[symbol].qty if symbol in positions else ZERO
        delta = targets[symbol] - held
        if delta == ZERO:
            continue
        quote = quotes.get(symbol)
        if quote is not None:
            reference = quote.price
        elif symbol in positions:
            reference = positions[symbol].price
        else:
            raise PlanError(f"no price for {symbol}")
        order = OrderIntent(
            symbol=symbol,
            side="buy" if delta > ZERO else "sell",
            qty=abs(delta),
            order_type=order_type,
            time_in_force=time_in_force,
            limit_price=None,
            reference_price=reference,
        )
        (buys if delta > ZERO else sells).append(order)

    held_positions = tuple(sorted((s, p.qty) for s, p in positions.items()))
    return Plan(
        session_date=session_date,
        orders=tuple(sells + buys),
        limits_hash=limits_hash,
        equity=equity,
        cash=account.cash,
        positions=held_positions,
    )
