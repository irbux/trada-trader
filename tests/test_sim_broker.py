"""Simulated broker fills, refusals and test controls."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

from trada.broker.base import BrokerRejected
from trada.broker.simulated import SimulatedBroker
from trada.models import OrderRequest
from trada.signals import SessionInputsFile, StaticMarketData

from tests.support.builders import BASIC_INPUTS, NOW, FixedClock

D = Decimal


@pytest.fixture
def sim(state_dir):
    return make(state_dir)


def make(state_dir, slippage="0"):
    return SimulatedBroker(state_dir / "sim-broker.json", starting_cash=D(100000),
                           slippage_bps=D(slippage),
                           market_data=StaticMarketData(SessionInputsFile(BASIC_INPUTS)),
                           clock=FixedClock(NOW))


def req(cid, symbol="AAA", side="buy", qty="10", order_type="market", limit=None):
    return OrderRequest(cid, symbol, side, D(qty), order_type, "day",
                        None if limit is None else D(limit))


def test_first_use_creates_the_account(sim):
    account = sim.get_account()
    assert account.equity == D(100000) and account.cash == D(100000)
    assert account.last_close_equity == D(100000) and account.status == "active"
    assert sim.get_positions() == {}


def test_market_order_fills_at_once_in_full(sim):
    order = sim.submit_order(req("c1"))
    assert order.status == "filled" and order.filled_qty == D(10)
    assert order.filled_avg_price == D("101.25")
    assert sim.get_account().cash == D(100000) - D("1012.50")
    assert sim.get_positions()["AAA"].qty == D(10)


def test_slippage_moves_the_fill_price(state_dir):
    sim = make(state_dir, slippage="10")
    buy = sim.submit_order(req("c1"))
    assert buy.filled_avg_price == D("101.25") * D("1.001")
    sell = sim.submit_order(req("c2", side="sell", qty="5"))
    assert sell.filled_avg_price == D("101.25") * D("0.999")


def test_state_survives_a_new_object(state_dir, sim):
    sim.submit_order(req("c1"))
    again = make(state_dir)
    assert again.get_positions()["AAA"].qty == D(10)
    assert again.get_order_by_client_id("c1").status == "filled"


@pytest.mark.parametrize("request_args,match", [
    (dict(symbol="ZZZ"), "unknown symbol"),
    (dict(qty="0"), "above 0"),
    (dict(qty="1000"), "insufficient cash"),
    (dict(side="sell", qty="1"), "held"),
])
def test_refusals(sim, request_args, match):
    with pytest.raises(BrokerRejected, match=match):
        sim.submit_order(req("c1", **request_args))
    assert sim.sim_order_count() == 0


def test_limit_order_not_marketable_stays_open(sim):
    order = sim.submit_order(req("c1", order_type="limit", limit="100"))
    assert order.status == "new" and not order.is_final
    assert sim.list_orders(since=NOW, open_only=True) == [order]


def test_limit_order_marketable_fills(sim):
    assert sim.submit_order(req("c1", order_type="limit", limit="102")).status == "filled"


def test_fill_fraction(sim):
    sim.sim_set_fill_fraction(D("0.5"), final=True)
    order = sim.submit_order(req("c1"))
    assert order.status == "canceled" and order.filled_qty == D(5)
    sim.sim_set_fill_fraction(D("0.5"), final=False)
    order = sim.submit_order(req("c2"))
    assert order.status == "partially_filled" and not order.is_final


def test_controls_change_the_account(sim):
    sim.sim_adjust_cash(D(-100))
    assert sim.get_account().cash == D(99900)
    sim.sim_adjust_position("BBB", D(2))
    assert sim.get_positions()["BBB"].qty == D(2)
    sim.sim_set_price("BBB", D(10))
    assert sim.get_account().equity == D(99920)
    sim.sim_roll_day()
    assert sim.get_account().last_close_equity == D(99920)
    outside = sim.sim_inject_order("CCC", "buy", D(1))
    assert outside.client_order_id.startswith("outside-")
    assert sim.get_positions()["CCC"].qty == D(1)


def test_list_orders_since(sim):
    sim.submit_order(req("c1"))
    later = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert len(sim.list_orders(since=NOW)) == 1
    assert sim.list_orders(since=later) == []
