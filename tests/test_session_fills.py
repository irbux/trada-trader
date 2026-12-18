"""Fills in a session: each fill is journaled once, at its own price, also after broker errors."""

import dataclasses
from decimal import Decimal

import pytest

from trada import reconcile as reconcile_module
from trada.broker.base import BrokerUnavailable
from trada.models import BrokerOrder, Mode

from tests.support.brokers import FailAfterFirstSubmit, HookBroker
from tests.support.builders import halts, make_env


def test_broker_errors_after_one_fill_still_journal_fill_snapshot_and_reconciliation(tmp_path):
    env = make_env(tmp_path)
    result = env.runner(FailAfterFirstSubmit(env.sim)).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.kill_engaged
    assert [r["data"]["trigger"] for r in env.records("kill_switch")][0] == "broker_errors"
    assert env.sim.sim_order_count() == 1
    fills = [r["data"] for r in env.records("fill")]
    assert [(f["symbol"], f["qty"]) for f in fills] == [("AAA", "197")]
    phases = [r["data"]["phase"] for r in env.records("account_snapshot")]
    assert phases == ["pre_session", "post_session"]
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True
    assert env.kill_engaged  # the kill switch stays engaged after a matched reconciliation


def order_events(env, event):
    return [r["data"]["client_order_id"] for r in env.records("order") if r["data"]["event"] == event]


def assert_each_fill_once(env, expected_filled=3):
    fills = [r["data"]["client_order_id"] for r in env.records("fill")]
    finals = order_events(env, "final")
    assert len(fills) == len(set(fills)) == expected_filled, fills
    assert len(finals) == len(set(finals)) == 3, finals
    end = env.records("session_end")[-1]["data"]
    assert end["orders_filled"] == expected_filled


class ListingFails(HookBroker):
    """The reconciliation listing (open_only=False) fails ``times`` times."""

    def __init__(self, inner, times, error):
        super().__init__(inner)
        self.times = times
        self.error = error
        self.on_fail = None

    def list_orders(self, *, since, open_only=False):
        if not open_only and self.times > 0:
            self.times -= 1
            if self.on_fail:
                self.on_fail()
            raise self.error
        return super().list_orders(since=since, open_only=open_only)


def test_post_session_failure_does_not_duplicate_fills(tmp_path):
    env = make_env(tmp_path)
    broker = ListingFails(env.sim, 1, RuntimeError("listing failed"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 1
    assert env.sim.sim_order_count() == 3
    assert_each_fill_once(env)
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"] == {"matched": True, "differences": []}
    assert env.kill_engaged  # internal error after submission start
    assert "internal_error" in halts(env)


def test_post_session_broker_errors_halt_and_settle_once(tmp_path):
    env = make_env(tmp_path)
    broker = ListingFails(env.sim, 3, BrokerUnavailable("listing down"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert [r["data"]["trigger"] for r in env.records("kill_switch")] == ["broker_errors"]
    assert "broker_errors" in halts(env)
    assert_each_fill_once(env)
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True


def test_broker_that_keeps_failing_still_halts_without_duplicates(tmp_path):
    env = make_env(tmp_path)
    broker = ListingFails(env.sim, 100, BrokerUnavailable("listing down"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert env.kill_engaged
    assert "broker_errors" in halts(env)
    assert env.records("reconciliation") == []
    assert_each_fill_once(env)


def test_partial_settlement_journals_only_the_open_orders(tmp_path):
    env = make_env(tmp_path)

    class HideBBB(ListingFails):
        hide = True

        def get_order_by_client_id(self, cid):
            order = super().get_order_by_client_id(cid)
            if order is not None and self.hide and order.symbol == "BBB":
                return dataclasses.replace(order, status="accepted", filled_qty=order.qty * 0,
                                           filled_avg_price=None)
            return order

    broker = HideBBB(env.sim, 1, RuntimeError("listing failed"))

    def reveal():
        broker.hide = False

    broker.on_fail = reveal
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    finals = order_events(env, "final")
    # AAA and CCC were final in the normal path; BBB only in the settlement.
    assert sorted(cid[12:15] for cid in finals) == ["AAA", "BBB", "CCC"]
    assert finals[-1][12:15] == "BBB"
    assert_each_fill_once(env)
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True


D = Decimal


def fill_value(data):
    """The cash value of a fill record, computed in the test."""
    if data.get("value") is not None:
        return D(data["value"])
    return D(data["qty"]) * D(data["price"])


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


def test_later_partial_fill_is_valued_at_its_own_price(tmp_path):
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


def test_old_fill_records_without_value_stay_readable():
    data = {"client_order_id": "c", "symbol": "AAA", "side": "buy", "qty": "10", "price": "98.5"}
    assert reconcile_module.fill_value(data) == D("985.0")
    JournaledFill = reconcile_module.JournaledFill
    assert JournaledFill("c", "AAA", "buy", D(10), D("98.5")).cash_value == D("985.0")
    assert JournaledFill("c", "AAA", "buy", D(10), D("98.5"), D(990)).cash_value == D(990)


@pytest.mark.parametrize("failing", ["fill", "final"])
def test_interrupted_fill_or_final_write_is_completed(tmp_path, monkeypatch, failing):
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


def test_fill_is_journaled_before_the_final_record(tmp_path):
    env = make_env(tmp_path)
    env.runner().run(Mode.PAPER)
    sequence = [(r["type"], r["data"]["client_order_id"]) for r in env.records()
                if r["type"] == "fill" or (r["type"] == "order" and r["data"]["event"] == "final")]
    for cid in {c for _, c in sequence}:
        kinds = [t for t, c in sequence if c == cid]
        assert kinds == ["fill", "order"], (cid, kinds)


class LatePriceBroker(HookBroker):
    """AAA fills 100 shares at 100 USD at once, but the broker reports the
    average price only after ``price_after`` lookups (``None``: never), or
    once the post-session listing failed (``on_listing_failure``)."""

    def __init__(self, inner, *, price_after=None, on_listing_failure=False):
        super().__init__(inner)
        self.order: BrokerOrder | None = None
        self.lookups = 0
        self.price_after = price_after
        self.on_listing_failure = on_listing_failure
        self.listing_failed = False

    def submit_order(self, request):
        assert request.symbol == "AAA" and request.qty == D(100)
        self.inner.sim_adjust_cash(D(-10000))
        self.inner.sim_adjust_position("AAA", D(100))
        self.order = BrokerOrder(request.client_order_id, "fake-1", "AAA", "buy", request.qty,
                                 "market", "day", None, "filled", D(100), None,
                                 self.inner.clock.now())
        return self.order

    def _with_price(self):
        self.order = dataclasses.replace(self.order, filled_avg_price=D(100))

    def get_order_by_client_id(self, cid):
        if self.order is not None and cid == self.order.client_order_id:
            self.lookups += 1
            if self.price_after is not None and self.lookups > self.price_after:
                self._with_price()
            return self.order
        return self.inner.get_order_by_client_id(cid)

    def list_orders(self, *, since, open_only=False):
        if self.on_listing_failure and not open_only and not self.listing_failed:
            self.listing_failed = True
            self._with_price()
            raise RuntimeError("listing failed")
        orders = list(self.inner.list_orders(since=since, open_only=open_only))
        if self.order is not None and (not open_only or not self.order.is_final):
            orders.append(self.order)
        return orders


def _fills(env):
    return [r["data"] for r in env.records("fill")]


def _finals(env):
    return [r for r in env.records("order") if r["data"]["event"] == "final"]


def test_fill_waits_for_the_price_then_is_journaled_once(tmp_path):
    env = make_env(tmp_path, weights={"AAA": "0.10125"})  # 100 shares at 101.25
    broker = LatePriceBroker(env.sim, price_after=1)  # first report: no price
    result = env.runner(broker).run(Mode.PAPER)

    assert broker.lookups >= 2  # the order was polled again for its price
    fills = _fills(env)
    assert len(fills) == 1
    assert D(fills[0]["qty"]) == D(100) and fill_value(fills[0]) == D(10000)
    assert all(fill_value(f) != 0 for f in fills)
    assert len(_finals(env)) == 1
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"] == {"matched": True, "differences": []}
    assert result.outcome == "CLEAN"
    assert not env.kill_engaged


def test_price_that_never_arrives_halts_without_a_zero_fill(tmp_path):
    env = make_env(tmp_path, weights={"AAA": "0.10125"})
    result = env.runner(LatePriceBroker(env.sim, price_after=None)).run(Mode.PAPER)

    assert _fills(env) == []  # no fill at 0 USD, and no fill at all
    assert _finals(env) == []  # the order is not settled
    halts = [r["data"] for r in env.records("halt")]
    assert any(h["reason"] == "order_not_final" and "no average fill price" in h["detail"]
               for h in halts)
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is False
    assert result.outcome == "HALTED"
    assert env.kill_engaged
    assert env.records("session_end")[0]["data"]["orders_filled"] == 0


def test_price_known_only_on_the_retry_is_journaled_on_the_retry(tmp_path):
    env = make_env(tmp_path, weights={"AAA": "0.10125"})
    broker = LatePriceBroker(env.sim, on_listing_failure=True)
    result = env.runner(broker).run(Mode.PAPER)

    assert result.outcome == "HALTED"  # the timeout and the listing error both halt
    fills = _fills(env)
    assert len(fills) == 1
    assert D(fills[0]["qty"]) == D(100) and fill_value(fills[0]) == D(10000)
    assert len(_finals(env)) == 1
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True
    assert env.records("session_end")[0]["data"]["orders_filled"] == 1
