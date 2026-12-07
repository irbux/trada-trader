"""Reconciliation of the broker against the journal records of a session. Pure function."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable, Mapping, Sequence

from trada.models import BrokerOrder, Position

ZERO = Decimal(0)


@dataclass(frozen=True)
class JournaledOrder:
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal


@dataclass(frozen=True)
class JournaledFill:
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal
    price: Decimal
    value: Decimal | None = None  # exact cash value; None in old records

    @property
    def cash_value(self) -> Decimal:
        return self.value if self.value is not None else self.qty * self.price


def fill_value(data: Mapping[str, Any]) -> Decimal:
    """Cash value of a ``fill`` record: ``value`` when present, else qty x price."""
    if data.get("value") is not None:
        return Decimal(data["value"])
    return Decimal(data["qty"]) * Decimal(data["price"])


@dataclass(frozen=True)
class ReconcileResult:
    differences: tuple[dict[str, Any], ...] = field(default=())

    @property
    def matched(self) -> bool:
        return not self.differences

    def to_data(self) -> dict[str, Any]:
        return {"matched": self.matched, "differences": list(self.differences)}


def reconcile(*, pre_cash: Decimal, pre_positions: Mapping[str, Decimal],
              orders: Sequence[JournaledOrder], fills: Iterable[JournaledFill],
              broker_orders: Sequence[BrokerOrder], broker_positions: Mapping[str, Position],
              broker_cash: Decimal, cash_tolerance: Decimal) -> ReconcileResult:
    diffs: list[dict[str, Any]] = []
    fills = list(fills)
    by_id = {o.client_order_id: o for o in broker_orders}
    journaled_ids = {o.client_order_id for o in orders}

    # 1. Orders.
    for order in orders:
        found = by_id.get(order.client_order_id)
        if found is None:
            diffs.append({"kind": "order_missing", "client_order_id": order.client_order_id,
                          "symbol": order.symbol, "expected": order.qty, "observed": None})
            continue
        if (found.symbol, found.side, found.qty) != (order.symbol, order.side, order.qty):
            diffs.append({"kind": "order_changed", "client_order_id": order.client_order_id,
                          "symbol": order.symbol,
                          "expected": [order.symbol, order.side, order.qty],
                          "observed": [found.symbol, found.side, found.qty]})
        if not found.is_final:
            diffs.append({"kind": "order_not_final", "client_order_id": order.client_order_id,
                          "symbol": order.symbol, "expected": "final", "observed": found.status})
    for broker_order in sorted(broker_orders, key=lambda o: o.client_order_id):
        if broker_order.client_order_id not in journaled_ids:
            diffs.append({"kind": "unexpected_order",
                          "client_order_id": broker_order.client_order_id,
                          "symbol": broker_order.symbol, "expected": None,
                          "observed": [broker_order.side, broker_order.qty, broker_order.status]})

    # 2. Positions.
    expected_qty: dict[str, Decimal] = dict(pre_positions)
    cash = pre_cash
    for fill in fills:
        sign = Decimal(1) if fill.side == "buy" else Decimal(-1)
        expected_qty[fill.symbol] = expected_qty.get(fill.symbol, ZERO) + sign * fill.qty
        cash -= sign * fill.cash_value
    symbols = sorted(set(expected_qty) | set(broker_positions))
    for symbol in symbols:
        expected = expected_qty.get(symbol, ZERO)
        observed = broker_positions[symbol].qty if symbol in broker_positions else ZERO
        if expected != observed:
            diffs.append({"kind": "position", "client_order_id": None, "symbol": symbol,
                          "expected": expected, "observed": observed})

    # 3. Cash.
    if abs(cash - broker_cash) > cash_tolerance:
        diffs.append({"kind": "cash", "client_order_id": None, "symbol": None,
                      "expected": cash, "observed": broker_cash})
    return ReconcileResult(tuple(diffs))
