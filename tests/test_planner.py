"""Planner rules of design note 9.3 and client_order_id."""

from __future__ import annotations

from datetime import date

import pytest

from trada.models import Quote, client_order_id
from trada.planner import PlanError, build_plan

from tests.support.builders import NOW, D, account, position

DAY = date(2026, 12, 7)


def quotes(**prices):
    return {s: Quote(D(p), NOW) for s, p in prices.items()}


def plan_for(weights, prices, acct=None, positions=None):
    return build_plan(DAY, {s: D(w) for s, w in weights.items()}, quotes(**prices),
                      acct or account(), positions or {}, "market", "day", "sha256:limits")


def test_target_quantity_is_floored_whole_shares():
    plan = plan_for({"AAA": "0.20"}, {"AAA": "101.25"})
    assert [(o.symbol, o.side, o.qty) for o in plan.orders] == [("AAA", "buy", D(197))]
    assert plan.orders[0].reference_price == D("101.25")


def test_held_symbol_without_weight_is_sold():
    positions = {"BBB": position("BBB", 10, 50)}
    plan = plan_for({}, {"BBB": "50"}, account("100000", "99500"), positions)
    assert [(o.symbol, o.side, o.qty) for o in plan.orders] == [("BBB", "sell", D(10))]


def test_zero_difference_is_skipped():
    positions = {"AAA": position("AAA", 200, 100)}
    plan = plan_for({"AAA": "0.20"}, {"AAA": "100"}, account("100000", "80000"), positions)
    assert plan.orders == ()


def test_sells_first_then_buys_each_sorted():
    positions = {"CCC": position("CCC", 5, 10), "DDD": position("DDD", 5, 10)}
    plan = plan_for({"BBB": "0.1", "AAA": "0.1"}, {"AAA": "10", "BBB": "10", "CCC": "10", "DDD": "10"},
                    account("100000", "99900"), positions)
    assert [(o.side, o.symbol) for o in plan.orders] == [
        ("sell", "CCC"), ("sell", "DDD"), ("buy", "AAA"), ("buy", "BBB")]


def test_negative_weight_is_refused():
    with pytest.raises(PlanError):
        plan_for({"AAA": "-0.1"}, {"AAA": "10"})


def test_weight_sum_above_one_is_refused():
    with pytest.raises(PlanError):
        plan_for({"AAA": "0.6", "BBB": "0.5"}, {"AAA": "10", "BBB": "10"})


def test_weight_sum_of_one_is_allowed():
    plan_for({"AAA": "0.5", "BBB": "0.5"}, {"AAA": "10", "BBB": "10"})


def test_missing_price_is_refused():
    with pytest.raises(PlanError):
        plan_for({"AAA": "0.1"}, {})


def test_plan_hash_is_stable_and_changes_with_the_plan():
    a = plan_for({"AAA": "0.20"}, {"AAA": "101.25"})
    b = plan_for({"AAA": "0.20"}, {"AAA": "101.25"})
    c = plan_for({"AAA": "0.21"}, {"AAA": "101.25"})
    assert a.plan_hash == b.plan_hash
    assert a.plan_hash != c.plan_hash
    assert a.plan_hash.startswith("sha256:") and len(a.plan_hash) == 71


def test_plan_body_has_no_mode():
    body = plan_for({"AAA": "0.20"}, {"AAA": "101.25"}).body()
    assert "mode" not in body
    assert body["schema"] == "trada/plan/1"
    assert set(body) == {"schema", "session_date", "orders", "limits_hash", "equity", "cash", "positions"}


def test_client_order_id_format():
    plan = plan_for({"AAA": "0.20"}, {"AAA": "101.25"})
    cid = plan.client_order_id(plan.orders[0])
    assert cid == f"td-20261207-AAA-{plan.plan_hash[7:23]}"
    assert len(cid) <= 39


def test_client_order_id_maximum_length():
    cid = client_order_id(DAY, "ABCDEFGHIJ", "sha256:" + "a" * 64)
    assert len(cid) == 39


def test_client_order_id_is_stable_and_changes_with_the_plan():
    a = plan_for({"AAA": "0.20"}, {"AAA": "101.25"})
    b = plan_for({"AAA": "0.20"}, {"AAA": "101.25"})
    c = plan_for({"AAA": "0.19"}, {"AAA": "101.25"})
    assert a.client_order_ids() == b.client_order_ids()
    assert a.client_order_ids()["AAA"] != c.client_order_ids()["AAA"]
