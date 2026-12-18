"""Hard rules layer: each limit passes at the limit and breaches above it."""

from __future__ import annotations

from decimal import Decimal

from trada.models import OrderIntent, Position
from trada.rules import check_account, check_plan, FundingInputs

from tests.support.backtest import _acc, make_limits, make_prereg
from tests.support.builders import account, D, fixture_limits, order, position


P100 = {"AAA": D(100), "BBB": D(100), "CCC": D(100), "DDD": D(100)}


def rules_of(report):
    return sorted({(b.rule, b.limit) for b in report.breaches})


def check(orders, *, acct=None, positions=None, prices=None, limits=None):
    return check_plan(orders, acct or account(), positions or {},
                      P100 if prices is None else prices, limits or fixture_limits())


# R1 allowed symbols
def test_r1_allowed_symbol_passes():
    assert check([order("AAA", "buy", 10)]).passed


def test_r1_symbol_not_allowed_breaches():
    report = check([order("DDD", "buy", 10)])
    assert rules_of(report) == [("R1", "allowed_symbols")]
    assert report.breaches[0].scope == "order" and report.breaches[0].symbol == "DDD"


def test_r1_empty_allowed_list_allows_nothing():
    report = check([order("AAA", "buy", 1)], limits=fixture_limits(allowed_symbols=()))
    assert ("R1", "allowed_symbols") in rules_of(report)


# R2 allowed order types
def test_r2_market_passes():
    assert check([order("AAA", "buy", 1, order_type="market")]).passed


def test_r2_limit_order_breaches():
    report = check([order("AAA", "buy", 1, order_type="limit", limit_price="100")])
    assert rules_of(report) == [("R2", "allowed_order_types")]


# R3 max order notional (25000)
def test_r3_at_limit_passes():
    assert check([order("AAA", "buy", 250)]).passed  # 250 x 100 = 25000


def test_r3_above_limit_breaches():
    report = check([order("AAA", "buy", 251)])
    assert rules_of(report) == [("R3", "max_order_notional")]
    assert report.breaches[0].observed == D(25100)
    assert report.breaches[0].allowed == D(25000)


def test_r3_uses_the_given_price_not_the_reference_price():
    # The planner's reference price says 1; the rules layer uses the price of 200.
    report = check([order("AAA", "buy", 200, ref="1")], prices={"AAA": D(200)})
    assert ("R3", "max_order_notional") in rules_of(report)


# R4 max orders per session
def test_r4_at_limit_passes():
    limits = fixture_limits(max_orders_per_session=3)
    assert check([order(s, "buy", 1) for s in ("AAA", "BBB", "CCC")], limits=limits).passed


def test_r4_above_limit_breaches():
    limits = fixture_limits(max_orders_per_session=3, allowed_symbols=("AAA", "BBB", "CCC", "DDD"))
    report = check([order(s, "buy", 1) for s in ("AAA", "BBB", "CCC", "DDD")], limits=limits)
    assert rules_of(report) == [("R4", "max_orders_per_session")]
    assert report.breaches[0].scope == "plan"


# R5 max turnover per session
def test_r5_at_limit_passes():
    limits = fixture_limits(max_turnover_per_session=D("0.20"))
    assert check([order("AAA", "buy", 100), order("BBB", "buy", 100)], limits=limits).passed


def test_r5_above_limit_breaches():
    limits = fixture_limits(max_turnover_per_session=D("0.20"))
    report = check([order("AAA", "buy", 100), order("BBB", "buy", 101)], limits=limits)
    assert rules_of(report) == [("R5", "max_turnover_per_session")]


# R6 max weight per symbol (0.35)
def _r6_setup():
    acct = account(equity="100000", cash="90000")
    positions = {"AAA": position("AAA", 100, 100)}
    limits = fixture_limits(max_order_notional=D(50000))
    return acct, positions, limits


def test_r6_at_limit_passes():
    acct, positions, limits = _r6_setup()
    assert check([order("AAA", "buy", 250)], acct=acct, positions=positions, limits=limits).passed


def test_r6_above_limit_breaches():
    acct, positions, limits = _r6_setup()
    report = check([order("AAA", "buy", 251)], acct=acct, positions=positions, limits=limits)
    assert rules_of(report) == [("R6", "max_weight_per_symbol")]
    assert report.breaches[0].observed == D("0.351")


# R7 max gross exposure
def _r7_setup():
    acct = account(equity="100000", cash="70000")
    positions = {"AAA": position("AAA", 300, 100)}
    limits = fixture_limits(max_gross_exposure=D("0.50"))
    return acct, positions, limits


def test_r7_at_limit_passes():
    acct, positions, limits = _r7_setup()
    assert check([order("BBB", "buy", 200)], acct=acct, positions=positions, limits=limits).passed


def test_r7_above_limit_breaches():
    acct, positions, limits = _r7_setup()
    report = check([order("BBB", "buy", 201)], acct=acct, positions=positions, limits=limits)
    assert rules_of(report) == [("R7", "max_gross_exposure")]


# R8 min cash buffer (0.02)
def _r8_limits():
    return fixture_limits(max_order_notional=D(1000000), max_weight_per_symbol=D(1),
                          max_turnover_per_session=D(2))


def test_r8_at_limit_passes():
    assert check([order("AAA", "buy", 980)], limits=_r8_limits()).passed  # cash 2000 = 0.02


def test_r8_below_limit_breaches():
    report = check([order("AAA", "buy", 981)], limits=_r8_limits())
    assert rules_of(report) == [("R8", "min_cash_buffer")]


# R9 no short position
def test_r9_sell_held_quantity_passes():
    acct = account(equity="100000", cash="99000")
    positions = {"AAA": position("AAA", 10, 100)}
    assert check([order("AAA", "sell", 10)], acct=acct, positions=positions).passed


def test_r9_sell_above_held_breaches():
    acct = account(equity="100000", cash="99000")
    positions = {"AAA": position("AAA", 10, 100)}
    report = check([order("AAA", "sell", 11)], acct=acct, positions=positions)
    assert rules_of(report) == [("R9", "no_short")]


def test_r9_sell_not_held_breaches():
    report = check([order("AAA", "sell", 1)])
    assert ("R9", "no_short") in rules_of(report)


# R10 quantity, price, one order per symbol
def test_r10_valid_plan_passes():
    assert check([order("AAA", "buy", 1), order("BBB", "buy", 1)]).passed


def test_r10_zero_quantity_breaches():
    assert ("R10", "positive_quantity") in rules_of(check([order("AAA", "buy", 0)]))


def test_r10_negative_quantity_breaches():
    assert ("R10", "positive_quantity") in rules_of(check([order("AAA", "buy", -5)]))


def test_r10_missing_price_breaches():
    report = check([order("AAA", "buy", 1)], prices={})
    assert ("R10", "price_available") in rules_of(report)


def test_r10_two_orders_for_one_symbol_breach():
    report = check([order("AAA", "buy", 1), order("AAA", "buy", 2)])
    assert ("R10", "one_order_per_symbol") in rules_of(report)


# Sell-only plans
def test_sell_only_plan_passes_r6_r7_r8():
    acct = account(equity="100000", cash="40000")
    positions = {"AAA": position("AAA", 600, 100)}
    limits = fixture_limits(max_gross_exposure=D("0.50"), min_cash_buffer=D("0.50"))
    report = check([order("AAA", "sell", 50)], acct=acct, positions=positions, limits=limits)
    assert report.passed


def test_same_plan_with_a_buy_breaches_r6_r7_r8():
    acct = account(equity="100000", cash="40000")
    positions = {"AAA": position("AAA", 600, 100)}
    limits = fixture_limits(max_gross_exposure=D("0.50"), min_cash_buffer=D("0.50"))
    report = check([order("AAA", "sell", 50), order("BBB", "buy", 1)], acct=acct,
                   positions=positions, limits=limits)
    assert {"R7", "R8"} <= {b.rule for b in report.breaches}


def test_every_breach_is_collected():
    report = check([order("DDD", "buy", 300), order("AAA", "buy", 0)])
    rules = {b.rule for b in report.breaches}
    assert {"R1", "R3", "R10"} <= rules
    assert not report.passed


def test_empty_plan_passes():
    assert check([]).passed


# Account checks A1 and A2
def test_a1_below_daily_loss_limit_passes():
    report = check_account(account(equity="97001", last_close="100000"), D(100000), fixture_limits())
    assert report.passed


def test_a1_daily_loss_at_limit_breaches():
    report = check_account(account(equity="97000", last_close="100000"), D(100000), fixture_limits())
    assert [b.rule for b in report.breaches] == ["A1"]
    assert report.breaches[0].observed == D("0.03")


def test_a1_without_reference_breaches():
    report = check_account(account(equity="100", last_close="0"), D(100), fixture_limits())
    assert "A1" in {b.rule for b in report.breaches}


def test_a2_below_drawdown_limit_passes():
    report = check_account(account(equity="85001"), D(100000), fixture_limits())
    assert report.passed


def test_a2_drawdown_at_limit_breaches():
    report = check_account(account(equity="85000"), D(100000), fixture_limits())
    assert [b.rule for b in report.breaches] == ["A2"]


def test_a2_peak_includes_current_equity():
    report = check_account(account(equity="120000"), D(100000), fixture_limits())
    assert report.passed


def test_rules_use_decimal_only():
    report = check([order("AAA", "buy", 251)])
    assert isinstance(report.breaches[0].observed, Decimal)


# Checks without a limit key (QA at 6c7cce7): each breach rejects the plan.
def _breach(report, rule, limit):
    assert not report.passed
    found = [b for b in report.breaches if (b.rule, b.limit) == (rule, limit)]
    assert found, rules_of(report)
    return found[0]


def test_r10_unknown_side_breaches():
    report = check([order("AAA", "short", 10)])
    breach = _breach(report, "R10", "known_side")
    assert breach.scope == "order" and breach.symbol == "AAA"
    assert breach.observed == "short" and breach.allowed == ["buy", "sell"]


def test_r5_zero_equity_breaches_positive_equity():
    report = check([order("AAA", "buy", 1)], acct=account("0", cash="1000"))
    breach = _breach(report, "R5", "positive_equity")
    assert breach.scope == "plan" and breach.observed == D(0)


def test_r5_negative_equity_breaches_positive_equity():
    report = check([order("AAA", "sell", 1)], acct=account("-500", cash="-500"),
                   positions={"AAA": position("AAA", 10, 100)})
    breach = _breach(report, "R5", "positive_equity")
    assert breach.observed == D(-500)


def test_r7_held_position_without_price_breaches_price_available():
    # CCC is held, is not in the plan, has no market price and no broker price.
    held = {"CCC": Position("CCC", D(10), None)}
    prices = {"AAA": D(100), "BBB": D(100)}
    report = check([order("AAA", "buy", 1)], positions=held, prices=prices)
    breach = _breach(report, "R7", "price_available")
    assert breach.scope == "plan" and breach.symbol == "CCC" and breach.observed is None
    assert rules_of(report) == [("R7", "price_available")]


def test_a2_zero_peak_breaches():
    report = check_account(account("0", last_close="1000"), D(0), fixture_limits())
    breach = _breach(report, "A2", "max_drawdown_from_peak")
    assert breach.scope == "account" and breach.observed is None


def test_a2_negative_peak_breaches():
    report = check_account(account("-500", last_close="1000"), D(-100), fixture_limits())
    breach = _breach(report, "A2", "max_drawdown_from_peak")
    assert breach.observed is None


def test_rejects_a_buy_with_no_reserved_mark():
    limits = make_limits(max_turnover_per_session="2.0")
    funding = FundingInputs(D(300), {}, D(0), make_prereg().fees)  # no reserved mark
    buy = OrderIntent("AAA", "buy", D(1), "market", "day", None, D(100))
    report = check_plan([buy], _acc("300", "300"), {}, {"AAA": D(100)}, limits, funding)
    assert any(b.rule == "R12" for b in report.breaches)
