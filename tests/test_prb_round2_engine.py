"""PR B round 2: engine follow-ups. F-2 (released liquidation cash stays locked until the
next scheduled allocation, A.2). Each test fails on the restored step-5 code (93c79c5).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal as D

from trada.backtest.engine import BookState, RunSpec, run_backtest
from trada.data.bars import History, regular_bar
from trada.data.events import Termination
from tests.support.backtest import FIXED, calendar, make_limits, make_prereg

CAL = calendar()
SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)


def _liquidation_history(term_day):
    days = CAL.sessions_between(date(2005, 2, 1), date(2005, 3, 2))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days if d <= term_day)
    return History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   terminations={"AAA": Termination("AAA", term_day, D(100))})


def _initial():
    return BookState(as_of=date(2005, 2, 1), cash=D(200), positions={"AAA": D(1)},
                     prior_close_equity=D(300), peak_equity=D(300))


def test_f2_liquidation_cash_stays_locked_until_the_next_allocation():
    FIXED.weights = {}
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