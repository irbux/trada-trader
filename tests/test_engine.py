"""Step 3 tests: fills, costs, fees, receivables, splits, latches, funding (T5-T22,
T85-T91). Expected values are computed by hand."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from trada.backtest.engine import BacktestError, BookState, run_backtest, RunSpec
from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Dividend, Split, Termination
from trada.data.synthetic import build_synthetic_history
from trada.prereg import load_registration
from trada.sizing import cut_to_book, PendingIntent, size_plan

from tests.support.backtest import (
    calendar,
    D,
    FIXED,
    flat_history,
    make_limits,
    make_prereg,
    sessions,
)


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


SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)


PREREG_PATH = Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml"


def _liquidation_history(term_day):
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 3, 2))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days if d <= term_day)
    return History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   terminations={"AAA": Termination("AAA", term_day, D(100))})


def _initial():
    return BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                     prior_close_equity=D(300), peak_equity=D(300))


def test_liquidation_cash_stays_locked_until_the_next_allocation():
    # The target holds the carried share so the warm-up-prefix decision does not sell it
    # before the termination (F-3 fixture).
    FIXED.weights = {"AAA": D("0.3333333333333333333333333333")}
    hist = _liquidation_history(date(2005, 2, 15))
    p = make_prereg()
    # Through 2005-02-28 the released proceeds are cash but locked: no March allocation yet.
    feb = run_backtest(hist, p, make_limits(), p.sizing,
                       RunSpec(date(2005, 2, 1), date(2005, 2, 28), SCHED, (1, 0), _initial()))
    assert feb.final_state.cash == D(300)
    assert feb.final_state.locked_cash == D(100)
    # At the 2005-03-01 month-start allocation the locked cash becomes spendable.
    mar = run_backtest(hist, p, make_limits(), p.sizing,
                       RunSpec(date(2005, 2, 1), date(2005, 3, 1), SCHED, (1, 0), _initial()))
    assert mar.final_state.cash == D(300)
    assert mar.final_state.locked_cash == D(0)


def test_sizing_uses_spendable_cash_not_locked_cash():
    # 130 USD cash, 90 USD locked liquidation cash, a due 1-share SPY buy in the delay
    # path. The due-order cut at the mid-month session 2005-02-02 must use the 40 USD
    # spendable budget, not the 130 USD total cash (review 10 / SME 11). Fails on aacaf6b.
    from trada.sizing import PendingIntent
    FIXED.weights = {"SPY": D("1.0")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 3, 2))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    hist = History(calendar=CAL, start=days[0], bars={"SPY": bars})
    p = make_prereg(symbols=("SPY",))
    initial = BookState(as_of=date(2005, 2, 1), cash=D(130), locked_cash=D(90), positions={},
                        prior_close_equity=D(130), peak_equity=D(130),
                        pending=(PendingIntent("SPY", "buy", D(1), D(105)),))
    sched = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)
    result = run_backtest(hist, p, make_limits(allowed_symbols=("SPY",), max_weight_per_symbol="1.0"),
                          p.sizing, RunSpec(date(2005, 2, 2), date(2005, 3, 2), sched, (1, 1), initial))
    first_buy = next(t for t in result.trades if t.side == "buy")
    assert first_buy.day == date(2005, 2, 2)
    # The due buy is cut to the 40 USD spendable budget, not the 130 USD total cash.
    assert first_buy.qty * D(100) <= D(40)


def _registered_history(end):
    p = load_registration(PREREG_PATH)
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": list(p.symbols),
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=end)
    limits = make_limits(allowed_symbols=p.symbols, max_weight_per_symbol="1.0")
    return hist, p, limits


def _cash_book(p, as_of):
    return BookState(as_of=as_of, cash=p.initial_equity_usd, positions={},
                     prior_close_equity=p.initial_equity_usd, peak_equity=p.initial_equity_usd)


def test_warmup_cash_book_is_refused():
    # The reported bug: a cash book dated 2005-12-30, start 2006-01-03, full history.
    # The registered lookback makes 2006-02-01 the first eligible session (T14).
    hist, p, limits = _registered_history(date(2006, 3, 1))
    initial = _cash_book(p, date(2005, 12, 30))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, limits, p.sizing,
                     RunSpec(date(2006, 1, 3), date(2006, 3, 1),
                             ((date(2006, 2, 1), p.variant_params(1)),), (1, 0), initial))


def test_state_not_the_session_before_start_is_refused():
    hist, p, limits = _registered_history(date(2006, 3, 1))
    start = date(2006, 2, 1)  # the first eligible session: T14 passes
    two_before = CAL.session_before(CAL.session_before(start))
    initial = _cash_book(p, two_before)
    with pytest.raises(BacktestError):
        run_backtest(hist, p, limits, p.sizing,
                     RunSpec(start, date(2006, 3, 1), ((start, p.variant_params(1)),), (1, 0), initial))


def test_valid_continuation_matches_a_single_run():
    hist, p, limits = _registered_history(date(2006, 4, 3))
    params = p.variant_params(1)
    full = run_backtest(hist, p, limits, p.sizing,
                        RunSpec(date(2006, 2, 1), date(2006, 3, 31),
                                ((date(2006, 2, 1), params),), (1, 0)))
    first = run_backtest(hist, p, limits, p.sizing,
                         RunSpec(date(2006, 2, 1), date(2006, 2, 28),
                                 ((date(2006, 2, 1), params),), (1, 0)))
    cont = run_backtest(hist, p, limits, p.sizing,
                        RunSpec(date(2006, 3, 1), date(2006, 3, 31),
                                ((date(2006, 3, 1), params),), (1, 0), first.final_state))
    full_march = [d for d in full.days if d.day >= date(2006, 3, 1)]
    assert [d.day for d in cont.days] == [d.day for d in full_march]
    assert [d.equity for d in cont.days] == [d.equity for d in full_march]


def test_trigger_session_is_halted_by_the_kill():
    FIXED.weights = {"AAA": D("0.5")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 8))

    def px(d):
        return D(100) if d <= date(2005, 2, 1) else D(50)

    bars = tuple(regular_bar(d, px(d), px(d), px(d), px(d)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars})
    p = make_prereg()
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0)))
    trigger = next(d for d in result.days if d.day == date(2005, 2, 2))
    assert trigger.halted is True
    assert trigger.halt_reason in ("A1", "daily_loss_limit")
    assert result.counters["kill_halted_sessions"] >= 1
    assert result.first_kill.day == date(2005, 2, 2)


def test_delayed_run_transfers_the_reservation_once():
    # The delayed run fills the intended quantity over two opens with no spurious
    # R12 rejection and no funding failure (R12/S6).
    FIXED.weights = {"AAA": D("0.3"), "BBB": D("0.3"), "CCC": D("0.3")}
    hist = flat_history(CAL, ["AAA", "BBB", "CCC"], date(2005, 1, 3), date(2005, 2, 10), price="100")
    p = make_prereg(symbols=("AAA", "BBB", "CCC"))
    limits = make_limits(allowed_symbols=("AAA", "BBB", "CCC"))
    sched = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 3}),)
    result = run_backtest(hist, p, limits, p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 10), sched, (1, 1)))
    assert result.first_funding_failure is None
    assert result.counters["rejected_plans"] == 0
    assert {t.day for t in result.trades} == {date(2005, 2, 2), date(2005, 2, 3)}
    total = {s: sum((t.qty for t in result.trades if t.symbol == s), D(0))
             for s in ("AAA", "BBB", "CCC")}
    assert all(q == D("0.9") for q in total.values())  # 0.495 + 0.405, no duplicate order


def test_common_first_execution_for_all_variants():
    # The common warm-up uses the longest registered lookback (252), not the variant
    # in the schedule. Test all six variants on both sides of the boundary: refusal
    # when only the 126 and 189 lookbacks are ready, and the same first execution
    # session for all six when the 252 lookback is ready (R20/S1, W3).
    from trada.prereg import load_registration
    from pathlib import Path
    prereg = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": list(prereg.symbols),
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    from trada.data.synthetic import build_synthetic_history
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2008, 6, 30))
    limits = make_limits(allowed_symbols=prereg.symbols, max_weight_per_symbol="1.0")
    # 2005-11-01 is a month-start with 210 prior closes: the 126 and 189 lookbacks are
    # ready, the common 252 is not. Every variant is refused before scoring.
    early = date(2005, 11, 1)
    prior = len(CAL.sessions_between(date(2005, 1, 3), CAL.session_before(early)))
    assert 190 <= prior < 253
    for variant in range(1, 7):
        params = prereg.variant_params(variant)
        spec = RunSpec(early, date(2006, 6, 30), ((early, params),), (1, 0))
        with pytest.raises(BacktestError):
            run_backtest(hist, prereg, limits, prereg.sizing, spec)
    # 2006-02-01 is the first session after the common warm-up close (2006-01-31).
    # All six variants trade on that first scored session.
    start = date(2006, 2, 1)
    first_days = []
    for variant in range(1, 7):
        params = prereg.variant_params(variant)
        spec = RunSpec(start, date(2008, 6, 30), ((start, params),), (1, 0))
        result = run_backtest(hist, prereg, limits, prereg.sizing, spec)
        first_days.append(result.trades[0].day if result.trades else None)
    assert all(d == start for d in first_days), first_days


def test_active_target_carries_across_a_mid_month_restart():
    # A mid-month restart keeps the previous active target and trades before the next
    # monthly decision (R12/S10). A price rise makes the carried target drift.
    FIXED.weights = {"AAA": D("0.5")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 3, 3))
    bars = tuple(regular_bar(d, D(100) if d <= date(2005, 2, 15) else D(130),
                             D(100) if d <= date(2005, 2, 15) else D(130),
                             D(100) if d <= date(2005, 2, 15) else D(130),
                             D(100) if d <= date(2005, 2, 15) else D(130)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars})
    p = make_prereg()
    limits = make_limits()
    first = run_backtest(hist, p, limits, p.sizing,
                         RunSpec(date(2005, 2, 1), date(2005, 2, 15), SCHED, (1, 0)))
    assert first.final_state.active_target is not None
    second = run_backtest(hist, p, limits, p.sizing,
                          RunSpec(date(2005, 2, 16), date(2005, 2, 25),
                                  ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),),
                                  (1, 0), first.final_state))
    # The carried target keeps trading mid-month, not idle until the next month.
    assert any(t.day < date(2005, 3, 1) for t in second.trades)


def test_kill_takes_precedence_over_same_day_funding():
    # A gap up that triggers a funding failure and a daily-loss kill on one day
    # counts that day as halted by the kill, with both records kept (R14/S12).
    FIXED.weights = {"AAA": D("0.97")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 8))
    bars = []
    for day in days:
        if day == date(2005, 2, 2):
            bars.append(regular_bar(day, D(130), D(130), D(90), D(90)))
        else:
            bars.append(regular_bar(day, D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars)})
    p = make_prereg()
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0)))
    assert result.first_kill is not None and result.first_funding_failure is not None
    assert result.first_kill.day == result.first_funding_failure.day == date(2005, 2, 2)
    trigger = next(d for d in result.days if d.day == date(2005, 2, 2))
    assert trigger.halt_reason in ("A1", "daily_loss_limit")
    assert result.counters["kill_halted_sessions"] >= 1


def test_missing_active_anchor_bar_stops_the_run():
    # An active symbol with no bar at the calendar anchor stops the run; the code
    # never substitutes an earlier session (S14, A.1, D.6). The old code gave weight 0.
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 28))
    anchor = date(2005, 1, 31)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days if d != anchor)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars})
    p = make_prereg(strategy="trend_rank")
    sched = ((date(2005, 2, 1), {"lookback_sessions": 5, "top_k": 1}),)
    with pytest.raises(BacktestError):
        run_backtest(hist, p, make_limits(allowed_symbols=("AAA",)), p.sizing,
                     RunSpec(date(2005, 2, 1), date(2005, 2, 28), sched, (1, 0)))


def test_delay_keeps_the_exact_full_close():
    # A queued full-close of a 0.0000005-share residual survives the due-queue check
    # at the exact quantity, not rounded to zero (SME6, C.3 step 11).
    p = make_prereg()
    queued = (PendingIntent("AAA", "sell", D("0.0000005"), D(0)),)
    account = SimpleNamespace(equity=D(300), cash=D(300))
    result = cut_to_book(queued=queued, marks={"AAA": D(100)}, stale=frozenset(),
                         account=account, positions={"AAA": D("0.0000005")},
                         limits=make_limits(), sizing=p.sizing, fee_model=p.fees,
                         cost_per_side=D("0.001"), order_type="market", time_in_force="day")
    sells = [o for o in result.orders if o.side == "sell"]
    assert sells and sells[0].qty == D("0.0000005")


def test_trace_records_the_final_holding_and_both_cash_values():
    # A 1.5-share holding at 100 USD permits a one-share sale. The marked residual is
    # the final 50 USD holding. Confirmed cash (150) and spendable cash (139.48) stay
    # separate (S4, A.3).
    p = make_prereg()
    account = SimpleNamespace(equity=D(300), cash=D(150))
    pending = (PendingIntent("BBB", "buy", D("0.1"), D("10.52")),)
    result = size_plan(session_date=date(2005, 2, 1), target_weights={"AAA": D(0)},
                       marks={"AAA": D(100)}, stale=frozenset(), blocked={"AAA": "whole"},
                       account=account, positions={"AAA": D("1.5")}, pending=pending,
                       limits=make_limits(), sizing=p.sizing, share_mode="whole",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    by_reason = {a.reason: a for a in result.adjustments}
    assert by_reason["marked_residual_holding"].before == D(50)
    assert by_reason["confirmed_cash"].before == D(150)
    assert by_reason["spendable_cash"].before == D("139.48")
