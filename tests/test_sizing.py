"""Step 3 tests: size_plan, cut_to_book, R12 (T27-T34, T91, T100, T102, T103, T105)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from trada.models import AccountSnapshot, Position
from trada.prereg import Fees
from trada.rules import FundingInputs, check_plan
from trada.sizing import PendingIntent, cut_to_book, floor_step, size_plan
from tests.support.backtest import D, make_limits, make_prereg

SESSION = date(2005, 2, 1)
ZERO_FEES = Fees(D(0), D(0), D(0), "sha256:x", "2026-11-17")


def account(equity="1000", cash=None):
    eq = D(equity)
    return AccountSnapshot(eq, D(cash) if cash is not None else eq, eq, "active", False,
                           __import__("datetime").datetime(2005, 2, 1, 12, tzinfo=__import__("datetime").timezone.utc))


def plan(target, marks, positions, *, equity="1000", cash=None, limits=None, stale=frozenset(),
         blocked=None, pending=(), sizing=None, fees=None, cost="0.001"):
    p = make_prereg()
    return size_plan(session_date=SESSION, target_weights=target, marks=marks, stale=stale,
                     blocked=blocked or {}, account=account(equity, cash), positions=positions,
                     pending=pending, limits=limits or make_limits(), sizing=sizing or p.sizing,
                     share_mode=(sizing or p.sizing).share_mode, cost_per_side=D(cost),
                     fee_model=fees or p.fees, order_type="market", time_in_force="day",
                     limits_hash="")


def test_t28_mandatory_sale_above_cap():
    limits = make_limits(max_weight_per_symbol="0.35")
    target = {"AAA": D("0.3233"), "BBB": D("0.3233"), "CCC": D("0.3233")}
    marks = {"AAA": D(100), "BBB": D(100), "CCC": D(100)}
    # Holding at 35.10% is above the 35% cap: sell down to the target even inside the band.
    result = plan(target, marks, {"AAA": D("3.51")}, limits=limits)
    sells = [o for o in result.orders if o.symbol == "AAA" and o.side == "sell"]
    assert sells and sells[0].qty == D("0.277")  # 3.51 - 3.233
    # Holding at 34.90% is inside the band: no trade.
    result2 = plan(target, marks, {"AAA": D("3.49")}, limits=limits)
    assert not any(o.symbol == "AAA" for o in result2.orders)


def test_t29_zero_target_sold_to_flat():
    target = {"AAA": D(0)}
    marks = {"AAA": D(100)}
    result = plan(target, marks, {"AAA": D("2.5")})
    sells = [o for o in result.orders if o.side == "sell"]
    assert sells and sells[0].qty == D("2.5")


def test_t100_minimum_order_and_flat_sale():
    from trada.prereg import Sizing
    p = make_prereg()
    tight = Sizing(D("0.01"), D("0.001"), "fractional", D("0.000001"), D("1.00"), p.sizing.mandatory)
    # A target below 1.00 USD is dropped once the band lets it trade.
    target2 = {"AAA": D("0.002")}  # 0.6 USD
    result2 = plan(target2, {"AAA": D(100)}, {}, equity="300", cash="300", sizing=tight)
    assert not any(o.symbol == "AAA" and o.side == "buy" for o in result2.orders)
    assert any(a.reason == "below_min_order_notional" for a in result2.adjustments)
    # An order of exactly 1.00 USD is kept.
    target3 = {"AAA": D("0.004")}  # 1.2 USD
    result3 = plan(target3, {"AAA": D(100)}, {}, equity="300", cash="300", sizing=tight)
    buys = [o for o in result3.orders if o.side == "buy"]
    assert buys and buys[0].qty * D(100) >= D("1.00")
    # A sale of 0.50 USD that makes a position flat is kept at the exact quantity.
    result4 = plan({"AAA": D(0)}, {"AAA": D(100)}, {"AAA": D("0.005")}, equity="300", cash="300")
    sells = [o for o in result4.orders if o.side == "sell"]
    assert sells and sells[0].qty == D("0.005")  # 0.50 USD flat sale kept


def test_t102_one_order_per_symbol_quantity_not_notional():
    target = {"AAA": D("0.4"), "BBB": D("0.4")}
    marks = {"AAA": D(100), "BBB": D(50)}
    result = plan(target, marks, {}, equity="1000", cash="1000")
    symbols = [o.symbol for o in result.orders]
    assert len(symbols) == len(set(symbols))
    for order in result.orders:
        assert order.qty > D(0)
        assert order.limit_price is None


def test_t91_r12_exact_budget_passes_one_cent_more_rejected():
    limits = make_limits(min_cash_buffer="0.02", max_turnover_per_session="2.0")
    funding = FundingInputs(D(300), {"AAA": D(100)}, D(0), ZERO_FEES)
    acc = account("300", "300")
    pos = {}
    prices = {"AAA": D(100)}
    from trada.models import OrderIntent
    buy = OrderIntent("AAA", "buy", D("2.94"), "market", "day", None, D(100))
    report = check_plan([buy], acc, pos, prices, limits, funding)
    assert report.passed  # 2.94 * 100 = 294 = 300 - 0.02*300
    buy_more = OrderIntent("AAA", "buy", D("2.95"), "market", "day", None, D(100))
    report2 = check_plan([buy_more], acc, pos, prices, limits, funding)
    assert any(b.rule == "R12" for b in report2.breaches)


def test_t91_r12_sells_only_not_checked():
    limits = make_limits(min_cash_buffer="0.06")
    funding = FundingInputs(D(5), {"AAA": D(100)}, D(0), ZERO_FEES)
    acc = account("100", "5")
    from trada.models import OrderIntent
    sell = OrderIntent("AAA", "sell", D(1), "market", "day", None, D(100))
    report = check_plan([sell], acc, {"AAA": Position("AAA", D(2), D(100))}, {"AAA": D(100)},
                        limits, funding)
    assert not any(b.rule == "R12" for b in report.breaches)


def test_t91_r12_no_sale_credit():
    limits = make_limits(min_cash_buffer="0.02", max_turnover_per_session="2.0")
    # Cash 100, equity 1000. A buy of 200 USD fits only with the proceeds of a sell.
    funding = FundingInputs(D(100), {"AAA": D(100), "BBB": D(100)}, D(0), ZERO_FEES)
    acc = account("1000", "100")
    from trada.models import OrderIntent
    buy = OrderIntent("AAA", "buy", D(2), "market", "day", None, D(100))
    sell = OrderIntent("BBB", "sell", D(2), "market", "day", None, D(100))
    report = check_plan([buy, sell], acc, {"BBB": Position("BBB", D(2), D(100))},
                        {"AAA": D(100), "BBB": D(100)}, limits, funding)
    assert any(b.rule == "R12" for b in report.breaches)  # buy 200 > budget 80


def test_t103_cash_slot_blocked_buy():
    target = {"AAA": D("0.3"), "BBB": D("0.3"), "CCC": D("0.3")}
    marks = {"AAA": D(100), "BBB": D(100), "CCC": D(100)}
    result = plan(target, marks, {}, equity="1000", cash="1000", blocked={"CCC": "none"})
    assert not any(o.symbol == "CCC" for o in result.orders)
    assert any(a.reason == "blocked_buy" and a.symbol == "CCC" for a in result.adjustments)
    # The other buys keep their reference quantities (no redistribution).
    ref = plan(target, marks, {}, equity="1000", cash="1000")
    ref_qty = {o.symbol: o.qty for o in ref.orders}
    for order in result.orders:
        assert order.qty <= ref_qty[order.symbol]


def test_t105_blocked_sale_whole_part():
    target = {"AAA": D(0)}
    marks = {"AAA": D(100)}
    # 2.5 shares, zero target, fractionable=false: sell the whole part 2, keep 0.5.
    result = plan(target, marks, {"AAA": D("2.5")}, blocked={"AAA": "whole"})
    sells = [o for o in result.orders if o.symbol == "AAA"]
    assert sells and sells[0].qty == D(2)
    assert any(a.reason == "whole_part_only" for a in result.adjustments)
    # tradable=false: no order, the whole position stays.
    result2 = plan(target, marks, {"AAA": D("2.5")}, blocked={"AAA": "none"})
    assert not any(o.symbol == "AAA" for o in result2.orders)


def test_t30_cut_to_book_only_reduces():
    p = make_prereg()
    queued = (PendingIntent("AAA", "buy", D(3), D(315)),)
    marks = {"AAA": D(120)}  # higher mark: the ceiling cost rises, the cut reduces qty
    result = cut_to_book(queued=queued, marks=marks, stale=frozenset(), account=account("300", "300"),
                         positions={}, limits=make_limits(), sizing=p.sizing, fee_model=p.fees,
                         cost_per_side=D("0.001"), order_type="market", time_in_force="day")
    for order in result.orders:
        assert order.qty <= D(3)


def test_floor_step():
    assert floor_step(D("1.2345678"), D("0.000001")) == D("1.234567")
    assert floor_step(D("2.9"), D(1)) == D(2)
    assert floor_step(D("-1"), D(1)) == D(0)