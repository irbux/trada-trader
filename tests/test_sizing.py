"""Step 3 tests: size_plan, cut_to_book, R12 (T27-T34, T91, T100, T102, T103, T105)."""

from __future__ import annotations

from datetime import date
from types import SimpleNamespace

from trada.backtest.engine import _pending_with_fees
from trada.fees import buy_fees
from trada.models import AccountSnapshot, Position
from trada.prereg import Fees
from trada.rules import check_plan, FundingInputs
from trada.sizing import cut_to_book, floor_step, PendingIntent, size_plan

from tests.support.backtest import _acc, D, make_limits, make_prereg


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


def _plan(target, marks, positions, *, equity="1000", cash=None, limits=None, sizing=None,
          blocked=None, pending=()):
    p = make_prereg()
    return size_plan(session_date=date(2005, 2, 1), target_weights=target, marks=marks,
                     stale=frozenset(), blocked=blocked or {}, account=_acc(equity, cash),
                     positions=positions, pending=pending, limits=limits or make_limits(),
                     sizing=sizing or p.sizing, share_mode=(sizing or p.sizing).share_mode,
                     cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                     time_in_force="day", limits_hash="")


def test_cap_and_scale_before_drift():
    # A 100% target with a 35% symbol cap sizes to the headroom-adjusted ceiling
    # 34.65%, not to a 49.50% position after the turnover cut (R11/S7).
    limits = make_limits(max_weight_per_symbol="0.35")
    result = _plan({"AAA": D(1)}, {"AAA": D(100)}, {}, equity="1000", cash="1000", limits=limits)
    buys = [o for o in result.orders if o.side == "buy"]
    assert buys and buys[0].qty == D("3.465")
    assert result.sized_weights["AAA"] == D("0.3465")


def test_blocked_symbol_recomputes_the_book():
    # Blocking SPY leaves the other reference quantities unchanged, and the returned
    # weights describe the real book (zero SPY), not the reference target (R24/S7).
    target = {"AAA": D("0.3"), "BBB": D("0.3"), "CCC": D("0.3")}
    marks = {"AAA": D(100), "BBB": D(100), "CCC": D(100)}
    limits = make_limits(max_weight_per_symbol="0.35")
    result = _plan(target, marks, {}, equity="1000", cash="1000", limits=limits,
                   blocked={"CCC": "none"})
    assert not any(o.symbol == "CCC" for o in result.orders)
    assert result.sized_weights["CCC"] == D(0)
    ref = _plan(target, marks, {}, equity="1000", cash="1000", limits=limits)
    ref_qty = {o.symbol: o.qty for o in ref.orders}
    for o in result.orders:
        assert o.qty <= ref_qty[o.symbol]


def test_stale_queued_buy_blocks_every_buy():
    # A stale intended buy in AAA blocks the queued BBB buy too: the global rule
    # evaluates the original queue, not the orders left after dropping AAA (R8/S8).
    queued = (PendingIntent("AAA", "buy", D(1), D(100)),
              PendingIntent("BBB", "buy", D("0.3"), D(30)))
    marks = {"BBB": D(100)}  # AAA has no mark (stale)
    result = cut_to_book(queued=queued, marks=marks, stale=frozenset({"AAA"}),
                         account=_acc("300", "300"), positions={}, limits=make_limits(),
                         sizing=make_prereg().sizing, fee_model=make_prereg().fees,
                         cost_per_side=D("0.001"), order_type="market", time_in_force="day")
    assert not any(o.side == "buy" for o in result.orders)


def test_blocked_sale_above_cap_is_infeasible():
    # A blocked holding at 50% against a 35% cap cannot be sold: the book is
    # infeasible, not feasible (R13/S9).
    p = make_prereg()
    limits = make_limits(max_weight_per_symbol="0.35")
    result = size_plan(session_date=date(2005, 2, 1), target_weights={"AAA": D("0.35")},
                       marks={"AAA": D(100)}, stale=frozenset(), blocked={"AAA": "none"},
                       account=_acc("300", "0"), positions={"AAA": D("1.5")}, pending=(),
                       limits=limits, sizing=p.sizing, share_mode="fractional",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    assert result.infeasible


def test_tiny_position_gets_an_exact_closing_sale():
    # A zero target for a 0.0000005-share position is an eligible closing request at
    # the exact quantity, not a order lost to rounding (R13/S9).
    p = make_prereg()
    result = size_plan(session_date=date(2005, 2, 1), target_weights={"AAA": D(0)},
                       marks={"AAA": D(100)}, stale=frozenset(), blocked={},
                       account=_acc("300", "300"), positions={"AAA": D("0.0000005")}, pending=(),
                       limits=make_limits(), sizing=p.sizing, share_mode="fractional",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    sells = [o for o in result.orders if o.side == "sell"]
    assert sells and sells[0].qty == D("0.0000005")


def test_delayed_reservation_sums_to_principals_plus_exact_fee():
    # The fee is allocated over actual dollar notionals, so all reservations sum to
    # the reserved principals plus the exact rounded buy fee (SME3).
    p = make_prereg()
    limits = make_limits()
    marks = {"AAA": D(10), "BBB": D(100)}
    orders = (SimpleNamespace(symbol="AAA", side="buy", qty=D("4.5")),
              SimpleNamespace(symbol="BBB", side="buy", qty=D("0.25")))
    pending = _pending_with_fees(orders, marks, limits, D("0.001"), p.fees, D(1))
    total_fee = buy_fees([(o.qty, o.qty * marks[o.symbol]) for o in orders], p.fees, D(1))
    principals = sum((o.qty * marks[o.symbol] * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
                      for o in orders), D(0))
    assert sum((pi.reserved_cost for pi in pending), D(0)) == principals + total_fee
    # A single order reserves the whole fee, not a quantity-squared fraction.
    single = _pending_with_fees((orders[0],), marks, limits, D("0.001"), p.fees, D(1))
    base = D("4.5") * D(10) * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
    assert single[0].reserved_cost == base + buy_fees([(D("4.5"), D(45))], p.fees, D(1))


def test_blocked_sales_make_the_cash_buffer_infeasible():
    # Three holdings of 100 USD exhaust a 300 USD book, each below the 35% cap; all
    # sales blocked. The final permitted book cannot restore the 6 USD buffer, so the
    # plan is infeasible and the trace holds the three C.3 values (SME5).
    p = make_prereg(symbols=("AAA", "BBB", "CCC"))
    limits = make_limits(max_weight_per_symbol="0.35", min_cash_buffer="0.02")
    marks = {"AAA": D(100), "BBB": D(100), "CCC": D(100)}
    account = SimpleNamespace(equity=D(300), cash=D(0))
    result = size_plan(session_date=date(2005, 2, 1),
                       target_weights={"AAA": D("0.3"), "BBB": D("0.3"), "CCC": D("0.3")},
                       marks=marks, stale=frozenset(),
                       blocked={"AAA": "none", "BBB": "none", "CCC": "none"},
                       account=account, positions={"AAA": D(1), "BBB": D(1), "CCC": D(1)},
                       pending=(), limits=limits, sizing=p.sizing, share_mode="fractional",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    assert result.infeasible and result.reason == "cash_buffer_unsellable_holding"
    reasons = {a.reason for a in result.adjustments}
    assert {"foregone_target_weight", "confirmed_cash", "marked_residual_holding"} <= reasons


def test_three_buy_reservations_sum_exactly_to_the_registered_fee():
    # Three equal dollar notionals split the fee into repeating decimals. The final
    # buy takes the remainder, so the sum is exact (N1).
    p = make_prereg(symbols=("AAA", "BBB", "CCC"))
    limits = make_limits()
    marks = {"AAA": D(10), "BBB": D(10), "CCC": D(10)}
    orders = tuple(SimpleNamespace(symbol=s, side="buy", qty=D(1)) for s in ("AAA", "BBB", "CCC"))
    pending = _pending_with_fees(orders, marks, limits, D("0.001"), p.fees, D(1))
    total_fee = buy_fees([(o.qty, o.qty * marks[o.symbol]) for o in orders], p.fees, D(1))
    principals = sum((o.qty * marks[o.symbol] * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
                      for o in orders), D(0))
    assert sum((pi.reserved_cost for pi in pending), D(0)) == principals + total_fee


def test_four_buy_fee_allocations_are_never_negative():
    # Four equal 30 USD buys of 1,000 shares incur a 2 cent fee. Rounding each equal
    # share up gave 1, 1, 1 and -1 cents at ad4148c. Each reservation must stay at or
    # above its principal, and the sum must equal the principals plus the fee (W4).
    p = make_prereg(symbols=("AAA", "BBB", "CCC", "DDD"))
    limits = make_limits()
    marks = {s: D("0.03") for s in ("AAA", "BBB", "CCC", "DDD")}
    orders = tuple(SimpleNamespace(symbol=s, side="buy", qty=D(1000))
                   for s in ("AAA", "BBB", "CCC", "DDD"))
    pending = _pending_with_fees(orders, marks, limits, D("0.001"), p.fees, D(1))
    total_fee = buy_fees([(o.qty, o.qty * marks[o.symbol]) for o in orders], p.fees, D(1))
    assert total_fee == D("0.02")
    principals = sum((o.qty * marks[o.symbol] * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
                      for o in orders), D(0))
    for pi in pending:
        base = pi.qty * marks[pi.symbol] * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
        assert pi.reserved_cost >= base
    assert sum((pi.reserved_cost for pi in pending), D(0)) == principals + total_fee
