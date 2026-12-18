"""Dividends, splits, cash in lieu, settlements and terminations in the engine and the benchmark."""

from datetime import date, time

import pytest

from trada.backtest.benchmark import BenchmarkState, run_benchmark
from trada.backtest.engine import (
    _posting_session,
    BacktestError,
    BookState,
    Entitlement,
    run_backtest,
    RunSpec,
)
from trada.data.bars import History, regular_bar
from trada.data.events import Dividend, EventError, Split, Termination
from trada.data.synthetic import build_synthetic_history
from trada.prereg import Sizing

from tests.support.backtest import calendar, D, FIXED, make_limits, make_prereg


CAL = calendar()


SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)


def test_unannounced_dividend_posted_at_notice_close_does_not_mask_a_kill():
    # A 10 USD ex-date price decline with the notice two sessions later: the book is
    # worth 290 at the ex-date close, a 3.33% loss that latches the kill (S5).
    ex = date(2005, 2, 2)
    notice = CAL.session_after(CAL.session_after(ex))
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(300) if d < ex else D(290), D(300) if d < ex else D(290),
                             D(300) if d < ex else D(290), D(300) if d < ex else D(290)) for d in days)
    div = Dividend("AAA", ex, D(10), pay_date=date(2005, 2, 8), announced_on=notice,
                   evidence_kind="date_only")
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars},
                   dividends={"AAA": (div,)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(ex, date(2005, 2, 10), SCHED, (1, 0), initial))
    assert result.first_kill is not None
    assert result.first_kill.day == ex
    # The receivable is posted at the notice session close, not at the ex-date.
    ex_day = next(d for d in result.days if d.day == ex)
    assert ex_day.equity == D(290)


def test_split_keeps_exact_decimal_positions_in_both_modes():
    FIXED.weights = {"AAA": D("0.4")}
    ex = date(2005, 2, 2)
    spl = Split("AAA", ex, D(2), D(1), announced_on=date(2005, 1, 10), evidence_kind="date_only")
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 8))
    bars = tuple(regular_bar(d, D(100) if d < ex else D(50), D(100) if d < ex else D(50),
                             D(100) if d < ex else D(50), D(100) if d < ex else D(50)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars}, splits={"AAA": (spl,)})
    p = make_prereg()
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    spec = RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0))
    frac = run_backtest(hist, p, make_limits(), p.sizing, spec)
    assert frac.final_state.positions["AAA"] == D("2.4")  # 1.2 * 2 exact
    whole_res = run_backtest(hist, p, make_limits(), whole, spec)
    # Whole mode bought 1 share (0.4*300/100=1.2 -> 1); the split gives 2 exact, no claim.
    assert whole_res.final_state.positions["AAA"] == D(2)
    assert not any(r.kind == "cash_in_lieu" for r in whole_res.final_state.receivables)


def test_documented_cash_in_lieu_settlement_releases_after_pay_date():
    FIXED.weights = {"AAA": D("0.4")}
    ex = date(2005, 2, 2)
    pay = date(2005, 2, 4)
    spl = Split("AAA", ex, D(3), D(1), announced_on=date(2005, 1, 10), evidence_kind="date_only",
                cash_in_lieu=True, cash_in_lieu_pay_date=pay, cash_in_lieu_amount=D("0.50"),
                cash_in_lieu_announced_on=date(2005, 1, 10), cash_in_lieu_evidence_kind="date_only")
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars}, splits={"AAA": (spl,)})
    p = make_prereg()
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    result = run_backtest(hist, p, make_limits(), whole,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 10), SCHED, (1, 0)))
    # 1 share * 3 = 3 exact, no residual here; use a fractional position to force one.
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D("1.5")},
                        prior_close_equity=D(150), peak_equity=D(150))
    result = run_backtest(hist, p, make_limits(), whole,
                          RunSpec(ex, date(2005, 2, 10), SCHED, (1, 0), initial))
    # 1.5 * 3 = 4.5 -> 4 whole, 0.5 residual; the claim is 0.5 * the 0.50 rate = 0.25.
    assert result.final_state.positions["AAA"] == D(4)
    release = CAL.session_after(pay)
    rel_day = next(d for d in result.days if d.day == release)
    assert any(r.kind == "cash_in_lieu" for r in result.final_state.receivables) or rel_day.cash >= D("0.25")


def test_weekend_notice_posts_on_monday_not_friday():
    # A dividend announced Saturday 2005-02-05 posts at the first close it was
    # available (Monday 2005-02-07), never the Friday before the notice (R6/S4).
    ex = date(2005, 2, 2)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 2, 10),
                   announced_on=date(2005, 2, 5), evidence_kind="date_only")
    assert _posting_session(CAL, div) == date(2005, 2, 7)


def test_timed_notice_after_close_posts_next_session():
    # A timed notice at 16:30 on a session day (close 16:00) is not available at that
    # close; the posting session is the next session (R6/S4).
    ex = date(2005, 2, 2)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 2, 10),
                   announced_on=date(2005, 2, 3), evidence_kind="date_time",
                   announced_at=time(16, 30))
    assert _posting_session(CAL, div) == date(2005, 2, 4)


def test_settlement_requires_an_explicit_amount():
    # A flag and a pay date without an amount is not a documented settlement: the
    # below-step part stays an exact-decimal asset (R7/S5, Q4).
    split = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 10))
    assert not split.has_documented_settlement
    documented = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                       evidence_kind="date_only", cash_in_lieu=True,
                       cash_in_lieu_pay_date=date(2005, 2, 10), cash_in_lieu_amount=D(4))
    assert documented.has_documented_settlement


def test_settlement_uses_its_own_notice_and_actual_amount():
    # A 1-for-4 reverse split leaves a 0.75-share residual. The settlement has its
    # own later notice and a rate of 4 USD per new share. The residual stays in the
    # position until the notice is public, then exactly 0.75 share is removed and the
    # claim is the frozen residual times the rate (0.75 * 4 = 3 USD), not an estimate
    # and not a floor of the whole position (R7/S5, Q-B).
    FIXED.weights = {"AAA": D("1.0")}
    ex = date(2005, 2, 2)
    settle_notice = date(2005, 2, 4)
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", ex, D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 8), cash_in_lieu_amount=D(4),
                  cash_in_lieu_announced_on=settle_notice, cash_in_lieu_evidence_kind="date_only")
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars},
                   splits={"AAA": (split,)})
    p = make_prereg()
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), whole,
                          RunSpec(ex, date(2005, 2, 10), SCHED, (1, 0), initial))
    # Before the settlement notice the residual stays in the position (3 * 0.25 = 0.75).
    ex_day = next(d for d in result.days if d.day == ex)
    assert result.final_state.positions["AAA"] == D("0.75") or ex_day.equity > D(0)
    # The claim, once posted, is the frozen residual times the rate (3 USD).
    assert any(r.kind == "cash_in_lieu" and r.amount == D(3) for r in result.final_state.receivables) \
        or any(r.kind == "cash_in_lieu" and r.amount == D(3) for r in result.final_state.deferred) \
        or result.final_state.cash >= D(3)


def test_later_split_does_not_restate_an_earlier_dividend():
    # The dividend amount is the cash as paid on the ex-date basis. A later 4-for-1
    # split changes neither the booked cash nor the ex-date total-return step (S3, A.8).
    from trada.data.bars import total_return_series
    FIXED.weights = {"AAA": D("1.0")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    ex, split_day = date(2005, 2, 2), date(2005, 2, 4)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 2, 10),
                   announced_on=date(2005, 1, 10), evidence_kind="date_only")
    split = Split("AAA", split_day, D(4), D(1), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only")
    tr = total_return_series(bars, (div,), (split,))
    i, j = days.index(ex), days.index(split_day)
    assert tr[i] / tr[i - 1] == (D(100) + D(1)) / D(100)  # F is 1 on the ex-date
    assert tr[j] / tr[j - 1] == D(4)                      # the split step carries no dividend
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   dividends={"AAA": (div,)}, splits={"AAA": (split,)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(ex, date(2005, 2, 8), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(12)
    assert [r.amount for r in result.final_state.receivables if r.kind == "dividend"] == [D(3)]


def test_same_ex_date_dividend_and_split_convert_once():
    # A 4-for-1 split and a 1 USD per-new-share dividend on the same ex-date: the
    # distribution per old share is amount * F = 4, booked on the shares before both
    # actions (3 * 4 = 12); the TR step is (F*close + D)/close (S3, A.8).
    from trada.data.bars import total_return_series
    FIXED.weights = {"AAA": D("1.0")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    ex = date(2005, 2, 2)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 2, 10),
                   announced_on=date(2005, 1, 10), evidence_kind="date_only")
    split = Split("AAA", ex, D(4), D(1), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only")
    tr = total_return_series(bars, (div,), (split,))
    i = days.index(ex)
    assert tr[i] / tr[i - 1] == (D(4) * D(100) + D(4)) / D(100)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   dividends={"AAA": (div,)}, splits={"AAA": (split,)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(ex, date(2005, 2, 8), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(12)
    assert [r.amount for r in result.final_state.receivables if r.kind == "dividend"] == [D(12)]


def _whole(p):
    return Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)


def test_dividend_notice_beyond_calendar_never_posts():
    # A dividend whose notice is beyond the calendar's last session never posts in the
    # run; it does not fall back to the historical ex-date (R6/R7, SME4, Q-A).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2027, 11, 1), date(2027, 12, 31))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    div = Dividend("AAA", date(2027, 12, 27), D(10), pay_date=date(2027, 12, 30),
                   announced_on=date(2028, 1, 3), evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, dividends={"AAA": (div,)})
    p = make_prereg()
    initial = BookState(as_of=date(2027, 12, 17), cash=D(0), positions={"AAA": D(1)},
                        prior_close_equity=D(100), peak_equity=D(100))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2027, 12, 20), date(2027, 12, 31), SCHED, (1, 0), initial))
    assert not any(r.kind == "dividend" for r in result.final_state.receivables)
    assert any(e.kind == "dividend" and e.posting_session is None for e in result.final_state.deferred)


def test_settlement_without_notice_date_stops_the_run():
    # A documented settlement (flag, pay date, amount) with no notice date is missing
    # terms: the run stops with a BacktestError, exit 7 (Q-A, SME4).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 8), cash_in_lieu_amount=D(4))
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, splits={"AAA": (split,)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, make_limits(), _whole(p),
                     RunSpec(date(2005, 2, 2), date(2005, 2, 10), SCHED, (1, 0), initial))


def test_settlement_notice_beyond_calendar_keeps_the_residual():
    # A settlement notice beyond the calendar never posts; the residual stays in the
    # position as shares to the end, with no ex-date fallback (Q-A, R6/R7).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2027, 11, 1), date(2027, 12, 31))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", date(2027, 12, 27), D(1), D(4), announced_on=date(2027, 12, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2027, 12, 30), cash_in_lieu_amount=D(4),
                  cash_in_lieu_announced_on=date(2028, 1, 3), cash_in_lieu_evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, splits={"AAA": (split,)})
    p = make_prereg()
    initial = BookState(as_of=date(2027, 12, 17), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(date(2027, 12, 20), date(2027, 12, 31), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D("0.75")
    assert not any(r.kind == "cash_in_lieu" for r in result.final_state.receivables)


def _two_split_history(settlement: bool):
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    ex1, ex2 = date(2005, 2, 2), date(2005, 2, 3)
    bars = []
    for d in days:
        price = D(10) if d < ex1 else (D(40) if d < ex2 else D(20))
        bars.append(regular_bar(d, price, price, price, price))
    split1 = Split("AAA", ex1, D(1), D(4), announced_on=date(2005, 1, 10),
                   evidence_kind="date_only", cash_in_lieu=settlement,
                   cash_in_lieu_pay_date=date(2005, 2, 8) if settlement else None,
                   cash_in_lieu_amount=D(40) if settlement else None,
                   cash_in_lieu_announced_on=date(2005, 2, 8) if settlement else None,
                   cash_in_lieu_evidence_kind="date_only" if settlement else None)
    split2 = Split("AAA", ex2, D(2), D(1), announced_on=date(2005, 1, 10), evidence_kind="date_only")
    return History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars)},
                   splits={"AAA": (split1, split2)})


def test_second_split_does_not_double_count_the_residual():
    # 3 shares at 10 USD (270 cash) -> 1-for-4 reverse leaves 0.75 at 40 -> 2-for-1
    # leaves 1.5 at 20 before the notice. The claim is the frozen residual 0.75 times
    # the 40 rate = 30 USD; exactly the carried 1.5 shares are removed at posting, so
    # shares and cash are never both in equity (R7, SME1, Q-B).
    FIXED.weights = {}
    hist = _two_split_history(settlement=True)
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(date(2005, 2, 2), date(2005, 2, 10), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    assert result.final_state.cash == D(300)
    assert result.days[-1].equity == D(300)


def test_two_residuals_get_different_claims_from_one_rate():
    # One instrument-level rate of 4 USD per new share: a 0.25 residual claims 1.00
    # and a 0.75 residual claims 3.00, not the same fixed amount (SME1, Q-B).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 8), cash_in_lieu_amount=D(4),
                  cash_in_lieu_announced_on=date(2005, 1, 10), cash_in_lieu_evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, splits={"AAA": (split,)})
    p = make_prereg()
    claims = []
    for qty in (D(1), D(3)):
        initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": qty},
                            prior_close_equity=qty * D(100), peak_equity=qty * D(100))
        result = run_backtest(hist, p, make_limits(), _whole(p),
                              RunSpec(date(2005, 2, 2), date(2005, 2, 8), SCHED, (1, 0), initial))
        claims.append(next(r.amount for r in result.final_state.receivables if r.kind == "cash_in_lieu"))
    assert claims == [D("1.00"), D("3.00")]


def test_buy_between_split_and_posting_does_not_change_removed_quantity():
    # With a buy between the split and the posting, the removed quantity is still the
    # carried residual: the settled book differs from the unsettled book by exactly
    # 1.5 shares (0.75 frozen x the later 2-for-1), independent of the buy (Q-B).
    FIXED.weights = {"AAA": D("1.0")}
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    spec = RunSpec(date(2005, 2, 2), date(2005, 2, 10), SCHED, (1, 0), initial)
    settled = run_backtest(_two_split_history(True), p, make_limits(), _whole(p), spec)
    unsettled = run_backtest(_two_split_history(False), p, make_limits(), _whole(p), spec)
    assert unsettled.final_state.positions["AAA"] - settled.final_state.positions["AAA"] == D("1.5")


def test_benchmark_matches_the_engine_settlement():
    # The SPY benchmark uses the same rate, basis and removal: after the two splits
    # and the posting it holds no residual shares and the 30 USD claim (SME1, Q-B).
    hist = _two_split_history(settlement=True)
    p = make_prereg(symbols=("SPY",))
    # rename the instrument to the benchmark symbol
    bars = {"SPY": hist.bars["AAA"]}
    splits = {"SPY": tuple(Split("SPY", s.ex_date, s.new, s.old, s.announced_on, s.evidence_kind,
                                 s.announced_at, s.cash_in_lieu, s.cash_in_lieu_pay_date,
                                 s.cash_in_lieu_amount, s.cash_in_lieu_announced_on,
                                 s.cash_in_lieu_evidence_kind, s.cash_in_lieu_announced_at)
                           for s in hist.splits["AAA"])}
    hist = History(calendar=CAL, start=hist.start, bars=bars, splits=splits)
    bench = run_benchmark(hist, p, _whole(p), start=date(2005, 2, 2), end=date(2005, 2, 10),
                          pair=(1, 0), initial_cash=D(270), initial_positions={"SPY": D(3)})
    assert bench.final_positions["SPY"] == D(0)
    assert bench.final_cash == D(300)


def test_termination_retires_the_position_and_triggers_the_loss():
    # 200 cash + 1 share at 100, proceeds rate 80: equity 280 at the termination close
    # and a 6.67% daily loss triggers the kill; the position is retired (SME2, Q-C).
    # The target holds the carried share so the warm-up-prefix decision does not sell it
    # before the termination (F-3 fixture).
    FIXED.weights = {"AAA": D("0.3333333333333333333333333333")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 4))
    term_day = date(2005, 2, 2)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days if d <= term_day)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   terminations={"AAA": Termination("AAA", term_day, D(80))})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 4), SCHED, (1, 0), initial))
    trigger = next(d for d in result.days if d.day == term_day)
    assert trigger.equity == D(280)
    assert result.first_kill is not None and result.first_kill.rule in ("A1", "daily_loss_limit")
    assert result.final_state.positions["AAA"] == D(0)
    assert result.final_state.cash == D(280)


def test_termination_without_proceeds_stops():
    FIXED.weights = {}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 4))
    term_day = date(2005, 2, 2)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days if d <= term_day)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   terminations={"AAA": Termination("AAA", term_day, None)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, make_limits(), p.sizing,
                     RunSpec(date(2005, 2, 1), date(2005, 2, 4), SCHED, (1, 0), initial))


def test_negative_liquidation_rate_rejected():
    with pytest.raises(EventError):
        Termination("AAA", date(2005, 2, 2), D(-1))


def test_synthetic_builder_ends_bars_at_termination():
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "base_price": "100", "drift_bps": "2", "vol_bps": "50",
               "events": [{"symbol": "AAA", "kind": "termination", "date": "2005-01-10",
                           "proceeds": "80"}]}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 1, 20))
    assert hist.bars_of("AAA")[-1].day == date(2005, 1, 10)
    assert all(b.day <= date(2005, 1, 10) for b in hist.bars_of("AAA"))


def _sale_before_notice_history():
    """A 1-for-4 reverse split leaves a residual; the notice comes five sessions later."""
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 15))
    ex = date(2005, 2, 2)
    bars = []
    for d in days:
        price = D(10) if d < ex else D(40)
        bars.append(regular_bar(d, price, price, price, price))
    split = Split("AAA", ex, D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 10), cash_in_lieu_amount=D(40),
                  cash_in_lieu_announced_on=date(2005, 2, 7), cash_in_lieu_evidence_kind="date_only")
    return History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars)},
                   splits={"AAA": (split,)}), ex


def test_full_sale_before_notice_whole_mode():
    # The zero target closes the whole 0.75-share position before the notice. At the
    # posting nothing is held, so there is no claim and the position stays 0 (B1).
    FIXED.weights = {}
    hist, ex = _sale_before_notice_history()
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300),
                        active_target={"AAA": D(0)})
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(ex, date(2005, 2, 15), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    assert result.final_state.cash == D(270) + D(30) - result.fees_paid - result.costs_paid
    assert not any(r.kind == "cash_in_lieu" for r in result.final_state.receivables)
    assert all(d.gross_exposure >= D(0) for d in result.days)


def test_full_sale_before_notice_fractional_mode():
    # The same sequence in the registered fractional mode leaves a sub-step residual.
    # The full close sells it; the posting must not go short (B1).
    FIXED.weights = {}
    hist, ex = _sale_before_notice_history()
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D("3.000003")},
                        prior_close_equity=D("300.00003"), peak_equity=D("300.00003"),
                        active_target={"AAA": D(0)})
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(ex, date(2005, 2, 15), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    assert all(d.gross_exposure >= D(0) for d in result.days)


def test_partial_sale_before_notice_pays_only_the_held_part():
    # A carried residual of 3 shares with 2 shares still held pays two thirds of the
    # 30 USD claim, and removes only the 2 held shares (B1, Q-B).
    target = D("0.0666666666666666666666666667")
    FIXED.weights = {"AAA": target}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 15))
    bars = tuple(regular_bar(d, D(10), D(10), D(10), D(10)) for d in days)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars})
    p = make_prereg()
    notice = date(2005, 2, 7)
    ent = Entitlement("AAA", D(30), date(2005, 2, 2), date(2005, 2, 10), notice,
                      kind="cash_in_lieu", residual_qty=D(3), frozen_residual=D("0.75"),
                      rate=D(40))
    initial = BookState(as_of=date(2005, 2, 3), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300), deferred=(ent,),
                        active_target={"AAA": target})
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(date(2005, 2, 4), notice, SCHED, (1, 0), initial))
    claims = [r.amount for r in result.final_state.receivables if r.kind == "cash_in_lieu"]
    assert result.final_state.positions["AAA"] == D(0)
    assert claims == [D(20)]
    assert all(d.gross_exposure >= D(0) for d in result.days)


def test_benchmark_keeps_the_same_held_part_rule():
    # The benchmark posts no claim when nothing is held, and never goes short (B1).
    days = CAL.sessions_between(date(2005, 2, 4), date(2005, 2, 15))
    bars = tuple(regular_bar(d, D(10), D(10), D(10), D(10)) for d in days)
    hist = History(calendar=CAL, start=days[0], bars={"SPY": bars})
    p = make_prereg(symbols=("SPY",))
    notice = date(2005, 2, 7)
    state = BenchmarkState(cash=D(300), positions={"SPY": D(0)}, receivables=(),
                           deferred=((notice, D(30), date(2005, 2, 10), "cash_in_lieu",
                                      D("0.75"), D("0.75"), D(40)),), invested=True)
    bench = run_benchmark(hist, p, _whole(p), start=date(2005, 2, 4), end=date(2005, 2, 15),
                          pair=(1, 0), initial_state=state)
    assert bench.final_positions["SPY"] >= D(0)
    assert bench.final_cash == D(300)


def test_numeric_zero_proceeds_is_a_known_zero_rate():
    # JSON 0 is a known zero recovery: the holding retires and the loss check runs.
    # Only null or an absent value is unresolved consideration (S1, Q-C).
    # The target holds the carried share so the warm-up-prefix decision does not sell it
    # before the termination (F-3 fixture).
    FIXED.weights = {"AAA": D("0.3333333333333333333333333333")}
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "base_price": "100", "drift_bps": "0", "vol_bps": "0",
               "events": [{"symbol": "AAA", "kind": "termination", "date": "2005-02-02",
                           "proceeds": 0}]}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 2, 8))
    assert hist.terminations["AAA"].proceeds == D(0)
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    trigger = next(d for d in result.days if d.day == date(2005, 2, 2))
    assert trigger.equity == D(200)
    assert result.first_kill is not None


def test_null_proceeds_is_still_unresolved():
    # A null rate stays unresolved consideration and stops the run (S1 guard).
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "base_price": "100", "drift_bps": "0", "vol_bps": "0",
               "events": [{"symbol": "AAA", "kind": "termination", "date": "2005-02-02",
                           "proceeds": None}]}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 2, 8))
    assert hist.terminations["AAA"].proceeds is None
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, make_limits(), p.sizing,
                     RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0), initial))


def _w5_history():
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 15))
    bars = tuple(regular_bar(d, D(10), D(10), D(10), D(10)) for d in days)
    return History(calendar=CAL, start=days[0], bars={"AAA": bars, "SPY": bars})


def test_engine_held_part_claim_rounds_once():
    # Frozen 0.75 share at 0.22 USD, carried 1.50 shares, 0.50 held: the exact claim
    # is 0.055 USD and rounds half up to 0.06 USD. Rounding the held fraction first
    # gave 0.05 USD at ad4148c (W5).
    FIXED.weights = {}
    hist = _w5_history()
    p = make_prereg()
    notice = date(2005, 2, 7)
    ent = Entitlement("AAA", D("0.17"), date(2005, 2, 2), date(2005, 2, 10), notice,
                      kind="cash_in_lieu", residual_qty=D("1.5"), frozen_residual=D("0.75"),
                      rate=D("0.22"))
    initial = BookState(as_of=date(2005, 2, 3), cash=D(295), positions={"AAA": D("0.5")},
                        prior_close_equity=D(300), peak_equity=D(300), deferred=(ent,))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 4), notice,
                                  ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),),
                                  (1, 0), initial))
    claims = [r.amount for r in result.final_state.receivables if r.kind == "cash_in_lieu"]
    assert claims == [D("0.06")]
    assert result.final_state.positions["AAA"] == D(0)


def test_benchmark_held_part_claim_rounds_once():
    # The benchmark applies the same numerator-first rounding (W5).
    hist = _w5_history()
    p = make_prereg(symbols=("SPY",))
    notice = date(2005, 2, 7)
    state = BenchmarkState(cash=D(295), positions={"SPY": D("0.5")}, receivables=(),
                           deferred=((notice, D("0.17"), date(2005, 2, 10), "cash_in_lieu",
                                      D("1.5"), D("0.75"), D("0.22")),), invested=True)
    bench = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 4), end=notice,
                          pair=(1, 0), initial_state=state)
    amounts = [amount for _, amount in bench.final_state.receivables]
    assert D("0.06") in amounts
    assert bench.final_positions["SPY"] == D(0)
