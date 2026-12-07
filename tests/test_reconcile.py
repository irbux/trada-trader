"""Reconciliation as a pure function."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from trada.models import BrokerOrder, Position
from trada.reconcile import JournaledFill, JournaledOrder, reconcile

T = datetime(2026, 12, 7, 14, 40, tzinfo=timezone.utc)
D = Decimal


def border(cid, symbol="AAA", side="buy", qty="10", status="filled", filled="10"):
    return BrokerOrder(cid, "sim-1", symbol, side, D(qty), "market", "day", None, status, D(filled),
                       D(100), T)


def base(**overrides):
    args = dict(
        pre_cash=D(10000), pre_positions={},
        orders=[JournaledOrder("td-1", "AAA", "buy", D(10))],
        fills=[JournaledFill("td-1", "AAA", "buy", D(10), D(100))],
        broker_orders=[border("td-1")],
        broker_positions={"AAA": Position("AAA", D(10), D(100))},
        broker_cash=D(9000), cash_tolerance=D("0.01"))
    args.update(overrides)
    return reconcile(**args)


def kinds(result):
    return {d["kind"] for d in result.differences}


def test_matching_state_reconciles():
    result = base()
    assert result.matched and result.to_data() == {"matched": True, "differences": []}


def test_cash_within_tolerance_matches():
    assert base(broker_cash=D("9000.01")).matched


def test_cash_change_is_a_difference():
    assert kinds(base(broker_cash=D("8999.98"))) == {"cash"}


def test_position_change_is_a_difference():
    result = base(broker_positions={"AAA": Position("AAA", D(11), D(100))})
    assert kinds(result) == {"position"}


def test_unknown_position_is_a_difference():
    result = base(broker_positions={"AAA": Position("AAA", D(10), D(100)),
                                    "BBB": Position("BBB", D(1), D(5))})
    assert kinds(result) == {"position"}


def test_outside_order_is_a_difference():
    result = base(broker_orders=[border("td-1"), border("outside-1", "CCC", qty="1", filled="1")])
    assert "unexpected_order" in kinds(result)


def test_order_not_final_is_a_difference():
    result = base(broker_orders=[border("td-1", status="partially_filled")])
    assert kinds(result) == {"order_not_final"}


def test_missing_order_is_a_difference():
    assert "order_missing" in kinds(base(broker_orders=[]))


def test_changed_order_is_a_difference():
    assert "order_changed" in kinds(base(broker_orders=[border("td-1", qty="11")]))


def test_sell_fill_adds_cash():
    result = reconcile(
        pre_cash=D(0), pre_positions={"AAA": D(10)},
        orders=[JournaledOrder("td-1", "AAA", "sell", D(10))],
        fills=[JournaledFill("td-1", "AAA", "sell", D(10), D(100))],
        broker_orders=[border("td-1", side="sell")], broker_positions={},
        broker_cash=D(1000), cash_tolerance=D("0.01"))
    assert result.matched
