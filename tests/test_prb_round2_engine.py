"""PR B round 2: engine follow-ups. F-2 (released liquidation cash stays locked until the
next scheduled allocation, A.2). Each test fails on the restored step-5 code (93c79c5).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from trada.backtest.engine import BacktestError, BookState, RunSpec, run_backtest
from trada.data.bars import History, regular_bar
from trada.data.events import Termination
from trada.data.synthetic import build_synthetic_history
from trada.prereg import load_registration
from tests.support.backtest import FIXED, calendar, make_limits, make_prereg

CAL = calendar()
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


def test_f2_liquidation_cash_stays_locked_until_the_next_allocation():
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


# --- R-9: sizing uses the spendable budget, not total cash --------------------------

def test_r9_sizing_uses_spendable_cash_not_locked_cash():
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


# --- F-3: a supplied/restored state must follow a valid scored session --------------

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


def test_f3_warmup_cash_book_is_refused():
    # The reported bug: a cash book dated 2005-12-30, start 2006-01-03, full history.
    # The registered lookback makes 2006-02-01 the first eligible session (T14).
    hist, p, limits = _registered_history(date(2006, 3, 1))
    initial = _cash_book(p, date(2005, 12, 30))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, limits, p.sizing,
                     RunSpec(date(2006, 1, 3), date(2006, 3, 1),
                             ((date(2006, 2, 1), p.variant_params(1)),), (1, 0), initial))


def test_f3_state_not_the_session_before_start_is_refused():
    hist, p, limits = _registered_history(date(2006, 3, 1))
    start = date(2006, 2, 1)  # the first eligible session: T14 passes
    two_before = CAL.session_before(CAL.session_before(start))
    initial = _cash_book(p, two_before)
    with pytest.raises(BacktestError):
        run_backtest(hist, p, limits, p.sizing,
                     RunSpec(start, date(2006, 3, 1), ((start, p.variant_params(1)),), (1, 0), initial))


def test_f3_valid_continuation_matches_a_single_run():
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