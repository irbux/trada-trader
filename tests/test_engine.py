"""Step 3 tests: fills, costs, fees, receivables, splits, latches, funding (T5-T22,
T85-T91). Expected values are computed by hand."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from trada.backtest.engine import BacktestError, BookState, RunSpec, run_backtest
from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Dividend, Split
from trada.sizing import PendingIntent
from tests.support.backtest import (D, FIXED, calendar, flat_history, sessions, make_limits,
                                    make_prereg)

CAL = calendar()
START = date(2005, 2, 1)
END = date(2005, 2, 3)
SCHEDULE = ((START, {"lookback_sessions": 1, "top_k": 1}),)


def run(hist, prereg, limits, *, start=START, end=END, pair=(1, 0), initial=None, schedule=SCHEDULE):
    spec = RunSpec(start, end, schedule, pair, initial)
    return run_backtest(hist, prereg, limits, prereg.sizing, spec)


def test_t5_buy_at_next_open_with_costs():
    FIXED.weights = {"AAA": D("0.4")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), END, price="100")
    result = run(hist, make_prereg(), make_limits())
    assert len(result.trades) == 1
    fill = result.trades[0]
    assert fill.qty == D("1.2")
    assert fill.price == D("100.1")           # open 100 * 1.0010
    assert fill.value == D("120.12")
    assert result.days[0].cash == D("179.87")  # 300 - 120.12 - 0.01 CAT
    assert result.days[0].equity == D("299.87")
    assert result.fees_paid == D("0.01")


def test_t6_sell_fees_sec_and_cat():
    FIXED.weights = {"AAA": D("0.5")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 2, 28), price="100")
    # Buy on Feb 1, then a zero target forces a sell on the next decision.
    p = make_prereg()
    limits = make_limits()
    spec = RunSpec(START, date(2005, 2, 28), SCHEDULE, (1, 0))
    first = run_backtest(hist, p, limits, p.sizing, spec)
    assert first.trades[0].side == "buy"
    # Now sell: target 0 from the start, with a position carried in. The carried state
    # is dated the session before the March window (F-3 continuation rule).
    FIXED.weights = {"AAA": D(0)}
    state = first.final_state
    hist2 = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 3, 3), price="100")
    spec2 = RunSpec(date(2005, 3, 1), date(2005, 3, 3),
                    ((date(2005, 3, 1), {"lookback_sessions": 1, "top_k": 1}),), (1, 0), state)
    result = run_backtest(hist2, p, limits, p.sizing, spec2)
    sells = [t for t in result.trades if t.side == "sell"]
    assert sells and sells[0].price == D("99.9")  # open 100 * 0.9990
    # SEC fee on the sell value, CAT on the shares; each rounded up to the cent.
    sell_value = sells[0].value
    assert result.fees_paid >= D("0.02")


def test_t7_stress_doubles_cost_and_rounded_fee():
    FIXED.weights = {"AAA": D("0.5")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), END, price="100")
    p = make_prereg()
    base = run(hist, p, make_limits(), pair=(1, 0))
    stress = run(hist, p, make_limits(), pair=(2, 0))
    assert base.trades[0].price == D("100.1")
    assert stress.trades[0].price == D("100.2")   # 20 bps
    assert base.fees_paid == D("0.01")
    assert stress.fees_paid == D("0.02")          # rounded fee doubled, not doubled before rounding


def test_t15_fresh_book_stays_in_cash_until_first_month_start():
    FIXED.weights = {"AAA": D("0.5")}
    # Start mid-month: the first decision is at the next month-end, so the book
    # stays in cash until the following month-start.
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 3, 3), price="100")
    p = make_prereg()
    spec = RunSpec(date(2005, 2, 10), date(2005, 3, 3),
                   ((date(2005, 3, 1), {"lookback_sessions": 1, "top_k": 1}),), (1, 0))
    result = run_backtest(hist, p, make_limits(), p.sizing, spec)
    # No trade before the first month-start on or after the start (2005-03-01).
    assert all(t.day >= date(2005, 3, 1) for t in result.trades)
    feb_days = [d for d in result.days if d.day < date(2005, 3, 1)]
    assert all(d.cash == D(300) for d in feb_days)


def test_t9_dividend_receivable_and_release():
    FIXED.weights = {"AAA": D("0.5")}
    days = sessions(CAL, date(2005, 1, 3), date(2005, 3, 10))
    ex = date(2005, 2, 2)
    pay = date(2005, 2, 4)
    div = Dividend("AAA", ex, D(1), pay_date=pay, announced_on=date(2005, 1, 10), evidence_kind="date_only")
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 3, 10), price="100",
                        dividends={"AAA": (div,)})
    p = make_prereg()
    result = run(hist, p, make_limits(), end=date(2005, 3, 10))
    # The receivable appears on the ex-date from the position before it (1.5 shares * 1).
    ex_day = next(d for d in result.days if d.day == ex)
    assert ex_day.equity >= D("299")  # position + receivable, no jump
    # It becomes cash at the first open after the pay date (2005-02-07), after the plan.
    release = CAL.session_after(pay)
    rel_day = next(d for d in result.days if d.day == release)
    assert rel_day.cash > ex_day.cash


def test_t11_split_doubles_positions_no_equity_jump():
    FIXED.weights = {"AAA": D("0.4")}
    ex = date(2005, 2, 2)
    spl = Split("AAA", ex, D(2), D(1), announced_on=date(2005, 1, 10), evidence_kind="date_only")
    # Price halves on the split date.
    days = sessions(CAL, date(2005, 1, 3), date(2005, 2, 8))
    bars = []
    for day in days:
        price = D(100) if day < ex else D(50)
        bars.append(regular_bar(day, price, price, price, price))
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars)}, splits={"AAA": (spl,)})
    p = make_prereg()
    result = run(hist, p, make_limits(), end=date(2005, 2, 8))
    pre = next(d for d in result.days if d.day == date(2005, 2, 1))
    post = next(d for d in result.days if d.day == ex)
    assert abs(post.equity - pre.equity) < D("1")  # no jump
    assert result.final_state.positions["AAA"] == D("2.4")  # 1.2 * 2


def test_t20_daily_loss_latches_kill():
    FIXED.weights = {"AAA": D("0.5")}
    days = sessions(CAL, date(2005, 1, 3), date(2005, 2, 8))
    bars = []
    for day in days:
        price = D(100) if day <= date(2005, 2, 1) else D(50)  # 50% drop on Feb 2
        bars.append(regular_bar(day, price, price, price, price))
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars)})
    p = make_prereg()
    result = run(hist, p, make_limits(), end=date(2005, 2, 8))
    assert result.first_kill is not None
    assert result.first_kill.day == date(2005, 2, 2)
    # No order after the kill.
    assert all(t.day <= date(2005, 2, 2) for t in result.trades)
    assert result.counters["kill_halted_sessions"] >= 1


def test_t22_rejected_plan_halts_one_session():
    FIXED.weights = {"AAA": D("0.5")}
    # A held symbol above the gross limit on a stale mark cannot be sold: the plan
    # is infeasible and the session is rejected. The next session trades again.
    days = sessions(CAL, date(2005, 1, 3), date(2005, 2, 8))
    bars = []
    for day in days:
        if day == date(2005, 1, 31):
            bars.append(Bar(day, "no_trade"))
        else:
            bars.append(regular_bar(day, D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars)})
    p = make_prereg()
    limits = make_limits(max_gross_exposure="0.5", max_weight_per_symbol="0.35")
    initial = BookState(as_of=date(2005, 1, 31), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run(hist, p, limits, end=date(2005, 2, 8), initial=initial)
    assert result.counters["rejected_plans"] >= 1
    assert result.first_kill is None  # a rejection is not a kill
    assert any(t.day > date(2005, 2, 1) for t in result.trades)  # trades again later


def test_t87_funding_failure_on_gap_up():
    FIXED.weights = {"AAA": D("0.97")}
    days = sessions(CAL, date(2005, 1, 3), date(2005, 2, 8))
    bars = []
    for day in days:
        # Close 100 through Feb 1; the open of Feb 2 gaps up 30% (above the 5% reserve).
        if day == date(2005, 2, 2):
            bars.append(regular_bar(day, D(130), D(130), D(130), D(100)))
        else:
            bars.append(regular_bar(day, D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars)})
    p = make_prereg()
    result = run(hist, p, make_limits(), end=date(2005, 2, 8))
    assert result.first_funding_failure is not None
    assert result.first_funding_failure.day == date(2005, 2, 2)
    assert all(t.day <= date(2005, 2, 2) for t in result.trades)


def test_t17_state_carry_equals_one_run():
    FIXED.weights = {"AAA": D("0.5")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 3, 3), price="100")
    p = make_prereg()
    limits = make_limits()
    whole = run(hist, p, limits, end=date(2005, 3, 3))
    first = run(hist, p, limits, end=date(2005, 2, 15))
    second = run(hist, p, limits, start=date(2005, 2, 16), end=date(2005, 3, 3),
                 initial=first.final_state,
                 schedule=((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),))
    assert abs(second.final_state.cash - whole.final_state.cash) < D("0.01")
    assert second.final_state.positions == whole.final_state.positions


def test_t18_param_schedule_must_be_month_start():
    FIXED.weights = {"AAA": D("0.5")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), END, price="100")
    p = make_prereg()
    bad = ((date(2005, 2, 10), {"lookback_sessions": 1, "top_k": 1}),)
    with pytest.raises(BacktestError):
        run(hist, p, make_limits(), schedule=bad)


def test_pair_not_registered_is_error():
    FIXED.weights = {"AAA": D("0.5")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), END, price="100")
    p = make_prereg()
    with pytest.raises(BacktestError):
        run(hist, p, make_limits(), pair=(3, 0))

def test_t16_delay_run_fills_one_open_later():
    FIXED.weights = {"AAA": D("0.4")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg()
    base = run(hist, p, make_limits(), end=date(2005, 2, 8), pair=(1, 0))
    delayed = run(hist, p, make_limits(), end=date(2005, 2, 8), pair=(1, 1))
    assert base.trades[0].day == date(2005, 2, 1)
    assert delayed.trades[0].day == date(2005, 2, 2)  # one open later


def test_t39_bar_class_decides_only_that_symbol_fill():
    FIXED.weights = {"AAA": D("0.3"), "BBB": D("0.3")}
    days = sessions(CAL, date(2005, 1, 3), date(2005, 2, 8))
    bars = {"AAA": [], "BBB": []}
    for day in days:
        if day == date(2005, 2, 1):
            bars["AAA"].append(Bar(day, "no_trade"))
            bars["BBB"].append(regular_bar(day, D(100), D(100), D(100), D(100)))
        else:
            bars["AAA"].append(regular_bar(day, D(100), D(100), D(100), D(100)))
            bars["BBB"].append(regular_bar(day, D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=date(2005, 1, 3),
                   bars={s: tuple(v) for s, v in bars.items()})
    p = make_prereg(symbols=("AAA", "BBB"))
    result = run(hist, p, make_limits(allowed_symbols=("AAA", "BBB")), end=date(2005, 2, 8))
    feb1 = [t for t in result.trades if t.day == date(2005, 2, 1)]
    assert {t.symbol for t in feb1} == {"BBB"}  # AAA did not fill, BBB did
    assert any(u["symbol"] == "AAA" for u in result.unfilled_orders)


def test_t98_whole_mode_zero_shares_for_expensive_symbol():
    from trada.prereg import Sizing
    FIXED.weights = {"AAA": D("0.3")}
    hist = flat_history(CAL, ["AAA"], date(2005, 1, 3), END, price="200")
    p = make_prereg()
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    spec = RunSpec(START, END, SCHEDULE, (1, 0))
    result = run_backtest(hist, p, make_limits(), whole, spec)
    # target 0.3 * 300 = 90 USD < 200 share price -> 0 shares, slot stays in cash.
    assert not result.trades
    assert result.final_state.cash == D(300)


def test_t70_causal_marks_and_orders_ignore_the_execution_bar():
    FIXED.weights = {"AAA": D("0.4")}
    days = sessions(CAL, date(2005, 1, 3), date(2005, 2, 8))
    bars_a = [regular_bar(d, D(100), D(100), D(100), D(100)) for d in days]
    hist_a = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars_a)})
    # Change every field of the bar of the first execution session and later bars.
    bars_b = []
    for d in days:
        if d >= date(2005, 2, 1):
            bars_b.append(regular_bar(d, D(150), D(160), D(140), D(155), D(9999)))
        else:
            bars_b.append(regular_bar(d, D(100), D(100), D(100), D(100)))
    hist_b = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars_b)})
    p = make_prereg()
    ra = run(hist_a, p, make_limits(), end=date(2005, 2, 8))
    rb = run(hist_b, p, make_limits(), end=date(2005, 2, 8))
    # The submitted order quantity of the first session is the same (sized from closes up to d).
    assert ra.trades[0].qty == rb.trades[0].qty
    assert ra.trades[0].day == rb.trades[0].day
