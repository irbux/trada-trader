"""Regression tests for review round 4 on trada-trader PR #5 (commit 00c121e).

Item 1: a fill without a broker average price must not be journaled at 0 USD.
Item 2: a failure to create the temporary HEAD must not change the day file.
"""

from __future__ import annotations

import dataclasses
import os
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from trada.clock import FixedClock
from trada.journal import HEAD_TMP_NAME, Journal, verify
from trada.models import BrokerOrder, Mode

from tests.support.brokers import HookBroker
from tests.support.builders import make_env

D = Decimal
NOW = datetime(2026, 12, 7, 14, 40, tzinfo=timezone.utc)


def fill_value(data):
    if data.get("value") is not None:
        return D(data["value"])
    return D(data["qty"]) * D(data["price"])


# ----- item 1: no average fill price -----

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


def test_round4_item1_fill_waits_for_the_price_then_is_journaled_once(tmp_path):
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


def test_round4_item1_price_that_never_arrives_halts_without_a_zero_fill(tmp_path):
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


def test_round4_item1_price_known_only_on_the_retry_is_journaled_on_the_retry(tmp_path):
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


# ----- item 2: the temporary HEAD cannot be created -----

def _journal(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    return jdir, journal


def _snapshot(jdir):
    return {p.name: p.read_bytes() for p in sorted(jdir.iterdir()) if p.name != ".lock"}


def _assert_refused_and_unchanged(jdir, journal, before, exc_type):
    with pytest.raises(exc_type):
        journal.append("alert", {"kind": "a", "message": "2"})
    assert _snapshot(jdir) == before  # day file and HEAD byte-identical, no HEAD.tmp
    assert not os.path.lexists(jdir / HEAD_TMP_NAME)


def test_round4_item2_head_tmp_create_failure_leaves_journal_unchanged(tmp_path, monkeypatch):
    jdir, journal = _journal(tmp_path)
    before = _snapshot(jdir)
    real_open = os.open

    def failing_open(path, flags, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == HEAD_TMP_NAME:
            raise PermissionError("injected: cannot create HEAD.tmp")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", failing_open)
    _assert_refused_and_unchanged(jdir, journal, before, PermissionError)
    monkeypatch.setattr(os, "open", real_open)
    journal.append("alert", {"kind": "a", "message": "2"})
    result = verify(jdir)
    assert result.ok and result.warnings == [] and result.last_seq == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_round4_item2_read_only_journal_folder_leaves_journal_unchanged(tmp_path):
    jdir, journal = _journal(tmp_path)
    before = _snapshot(jdir)
    os.chmod(jdir, 0o555)
    try:
        _assert_refused_and_unchanged(jdir, journal, before, PermissionError)
    finally:
        os.chmod(jdir, 0o755)
    result = verify(jdir)
    assert result.ok and result.warnings == [] and result.last_seq == 1


def test_round4_item2_failed_day_file_write_removes_head_tmp(tmp_path, monkeypatch):
    jdir, journal = _journal(tmp_path)
    before = _snapshot(jdir)
    real_write = os.write

    def failing_write(fd, data):
        raise OSError("injected: day file write failed")

    monkeypatch.setattr(os, "write", failing_write)
    _assert_refused_and_unchanged(jdir, journal, before, OSError)
    monkeypatch.setattr(os, "write", real_write)
    journal.append("alert", {"kind": "a", "message": "2"})
    assert verify(jdir).ok
