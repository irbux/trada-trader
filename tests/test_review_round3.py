"""Regression tests for review round 3 on trada-trader PR #5 (commit 15aa804).

Item 1: fill value on a later partial fill. Item 2: a fill missing after an
interrupted write. Item 3 (a refused append changes the day file) is in
``test_review_round2.py`` (the r5b tests).
"""

from __future__ import annotations

import dataclasses
from decimal import Decimal

import pytest

from trada.models import BrokerOrder, Mode
from trada import reconcile as reconcile_module

from tests.support.brokers import HookBroker
from tests.support.builders import make_env

D = Decimal


def fill_value(data):
    """The cash value of a fill record, computed in the test."""
    if data.get("value") is not None:
        return D(data["value"])
    return D(data["qty"]) * D(data["price"])


# ----- item 1: the value of a later partial fill -----

class TwoPriceBroker(HookBroker):
    """AAA fills 50 shares at 98 first. The rest (50 at 102) fills while the
    post-session listing fails once, so the broker then reports 100 at an
    average of 100. The inner simulated broker keeps the cash and positions."""

    def __init__(self, inner):
        super().__init__(inner)
        self.order: BrokerOrder | None = None
        self.listing_failed = False

    def submit_order(self, request):
        assert request.symbol == "AAA" and request.qty == D(100)
        self.inner.sim_adjust_cash(D(-4900))
        self.inner.sim_adjust_position("AAA", D(50))
        self.order = BrokerOrder(request.client_order_id, "fake-1", "AAA", "buy", request.qty,
                                 "market", "day", None, "partially_filled", D(50), D(98),
                                 self.inner.clock.now())
        return self.order

    def get_order_by_client_id(self, cid):
        if self.order is not None and cid == self.order.client_order_id:
            return self.order
        return self.inner.get_order_by_client_id(cid)

    def list_orders(self, *, since, open_only=False):
        if not open_only and not self.listing_failed:
            self.listing_failed = True
            self.inner.sim_adjust_cash(D(-5100))  # 50 more at 102
            self.inner.sim_adjust_position("AAA", D(50))
            self.order = dataclasses.replace(self.order, status="filled", filled_qty=D(100),
                                             filled_avg_price=D(100))
            raise RuntimeError("listing failed")
        orders = list(self.inner.list_orders(since=since, open_only=open_only))
        if self.order is not None and (not open_only or not self.order.is_final):
            orders.append(self.order)
        return orders


def test_round3_item1_later_partial_fill_is_valued_at_its_own_price(tmp_path):
    env = make_env(tmp_path, weights={"AAA": "0.10125"})  # 100 shares at 101.25
    result = env.runner(TwoPriceBroker(env.sim)).run(Mode.PAPER)
    assert result.outcome == "HALTED"  # the injected listing error halts the session

    fills = [r["data"] for r in env.records("fill")]
    assert [(f["qty"], f["value"]) for f in fills] == [("50", "4900"), ("50", "5100")]
    assert D(fills[0]["price"]) == D(98) and D(fills[1]["price"]) == D(102)
    assert sum(D(f["qty"]) for f in fills) == D(100)
    assert sum(fill_value(f) for f in fills) == D(10000)

    finals = [r for r in env.records("order") if r["data"]["event"] == "final"]
    assert len(finals) == 1
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"] == {"matched": True, "differences": []}
    post = [r["data"] for r in env.records("account_snapshot") if r["data"]["phase"] == "post_session"]
    assert D(post[-1]["cash"]) == D(90000)
    assert env.records("session_end")[0]["data"]["orders_filled"] == 1


def test_round3_item1_old_fill_records_without_value_stay_readable():
    data = {"client_order_id": "c", "symbol": "AAA", "side": "buy", "qty": "10", "price": "98.5"}
    assert reconcile_module.fill_value(data) == D("985.0")
    JournaledFill = reconcile_module.JournaledFill
    assert JournaledFill("c", "AAA", "buy", D(10), D("98.5")).cash_value == D("985.0")
    assert JournaledFill("c", "AAA", "buy", D(10), D("98.5"), D(990)).cash_value == D(990)


# ----- item 2: an interrupted write between the fill and the final record -----

@pytest.mark.parametrize("failing", ["fill", "final"])
def test_round3_item2_interrupted_fill_or_final_write_is_completed(tmp_path, monkeypatch, failing):
    env = make_env(tmp_path)
    real_append = env.journal.append
    left = {"n": 1}

    def flaky(record_type, data, *, session_id=None):
        hit = (record_type == "fill" if failing == "fill"
               else record_type == "order" and data.get("event") == "final")
        if hit and left["n"] > 0:
            left["n"] -= 1
            raise OSError("injected journal write failure")
        return real_append(record_type, data, session_id=session_id)

    monkeypatch.setattr(env.journal, "append", flaky)
    result = env.runner().run(Mode.PAPER)
    assert left["n"] == 0  # the failure happened
    assert result.outcome == "HALTED"
    assert "internal_error" in [r["data"]["reason"] for r in env.records("halt")]

    broker_orders = {o.client_order_id: o for o in env.sim.list_orders(since=env.clock.now().replace(year=2000))}
    assert len(broker_orders) == 3
    finals = [r["data"]["client_order_id"] for r in env.records("order") if r["data"]["event"] == "final"]
    assert sorted(finals) == sorted(broker_orders)  # exactly one final record per order
    for cid, order in broker_orders.items():
        fills = [r["data"] for r in env.records("fill") if r["data"]["client_order_id"] == cid]
        assert sum(D(f["qty"]) for f in fills) == order.filled_qty
        assert sum(fill_value(f) for f in fills) == order.filled_qty * order.filled_avg_price
    assert env.records("session_end")[0]["data"]["orders_filled"] == 3
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True


def test_round3_item2_fill_is_journaled_before_the_final_record(tmp_path):
    env = make_env(tmp_path)
    env.runner().run(Mode.PAPER)
    sequence = [(r["type"], r["data"]["client_order_id"]) for r in env.records()
                if r["type"] == "fill" or (r["type"] == "order" and r["data"]["event"] == "final")]
    for cid in {c for _, c in sequence}:
        kinds = [t for t, c in sequence if c == cid]
        assert kinds == ["fill", "order"], (cid, kinds)
