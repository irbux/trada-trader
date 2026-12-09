"""Regression tests for PR #6 warm-up round on top of ad4148c.

W1 is the blocker: T14 counted the first scored session and did not require the
scored window to start after the common warm-up month-end close. W4 and W5 are
source fixes. W2 and W3 strengthen the moved round-5 tests; their guards also hold
on ad4148c, whose source was correct but whose tests lost coverage.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from trada.backtest.benchmark import BenchmarkState, run_benchmark
from trada.backtest.engine import (BacktestError, BookState, Entitlement, RunSpec,
                                   _pending_with_fees, run_backtest)
from trada.data.bars import History, regular_bar
from trada.data.synthetic import build_synthetic_history
from trada.fees import buy_fees
from trada.prereg import load_registration
from tests.support.backtest import D, FIXED, calendar, make_limits, make_prereg

CAL = calendar()
REPO = Path(__file__).resolve().parent.parent
PREREG_PATH = REPO / "prereg" / "base-trend-001.toml"
SYMBOLS = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"]
FIXTURE = {"schema": "trada/synthetic/1", "seed": 7, "symbols": SYMBOLS,
           "base_price": "100", "drift_bps": "2", "vol_bps": "50"}


def _limits(prereg):
    return make_limits(allowed_symbols=prereg.symbols, max_weight_per_symbol="1.0")


# --- W1: the scored window must start after the common warm-up month-end close ----

def test_w1_cli_refuses_starts_before_the_first_eligible_session(tmp_path, capsys):
    # 2006-01-03, 2006-01-04 and 2006-01-31 precede the first eligible session
    # 2006-02-01. The CLI refuses them with exit 7; 2006-02-01 is accepted (W1).
    from trada.cli import main
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps(FIXTURE))
    for start in ("2006-01-03", "2006-01-04", "2006-01-31"):
        code = main(["--config", str(REPO / "config" / "trada.toml"), "backtest",
                     "--prereg", str(PREREG_PATH), "--synthetic", str(fixture),
                     "--start", start, "--end", "2006-04-03", "--variant", "1"])
        capsys.readouterr()
        assert code == 7, start
    code = main(["--config", str(REPO / "config" / "trada.toml"), "backtest",
                 "--prereg", str(PREREG_PATH), "--synthetic", str(fixture),
                 "--start", "2006-02-01", "--end", "2006-04-03", "--variant", "1"])
    capsys.readouterr()
    assert code == 0


def test_w1_warm_up_boundary_counts_closes_before_the_window():
    # The 2005-12-30 month-end has exactly 252 closes from 2005-01-03; the common
    # warm-up needs 253, so it ends at 2006-01-31. A window from 2006-01-03 would
    # score the January warm-up and is refused. ad4148c counted the first scored
    # session (253 inclusive) and accepted it (W1).
    prereg = load_registration(PREREG_PATH)
    hist = build_synthetic_history(FIXTURE, CAL, start=date(2005, 1, 3), end=date(2006, 6, 30))
    assert len(CAL.sessions_between(date(2005, 1, 3), date(2005, 12, 30))) == 252
    with pytest.raises(BacktestError):
        run_backtest(hist, prereg, _limits(prereg), prereg.sizing,
                     RunSpec(date(2006, 1, 3), date(2006, 6, 30),
                             ((date(2006, 1, 3), prereg.variant_params(1)),), (1, 0)))
    # With exactly 253 closes at the 2006-01-31 month-end, the next session is the
    # first eligible scored session and trades on that day (W1 guard).
    hist2 = build_synthetic_history(FIXTURE, CAL, start=CAL.session_at(19), end=date(2006, 6, 30))
    assert len(CAL.sessions_between(CAL.session_at(19), date(2006, 1, 31))) == 253
    result = run_backtest(hist2, prereg, _limits(prereg), prereg.sizing,
                          RunSpec(date(2006, 2, 1), date(2006, 6, 30),
                                  ((date(2006, 2, 1), prereg.variant_params(1)),), (1, 0)))
    assert result.trades and result.trades[0].day == date(2006, 2, 1)


def test_w1_all_six_variants_trade_on_the_first_eligible_session():
    # The 2006-02-01 control: every variant trades on its first scored session, with
    # no cash warm-up session inside the window (W1).
    prereg = load_registration(PREREG_PATH)
    hist = build_synthetic_history(FIXTURE, CAL, start=date(2005, 1, 3), end=date(2006, 6, 30))
    start = date(2006, 2, 1)
    for variant in range(1, 7):
        result = run_backtest(hist, prereg, _limits(prereg), prereg.sizing,
                              RunSpec(start, date(2006, 6, 30),
                                      ((start, prereg.variant_params(variant)),), (1, 0)))
        assert result.trades and result.trades[0].day == start
        assert result.days[0].day == start


# --- W4: a fee allocation is never negative and never above the remaining fee -----

def test_w4_four_buy_fee_allocations_are_never_negative():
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


# --- W5: the held-part claim rounds once, after multiplying the numerator ---------

def _w5_history():
    days = CAL.sessions_between(date(2005, 2, 3), date(2005, 2, 15))
    bars = tuple(regular_bar(d, D(10), D(10), D(10), D(10)) for d in days)
    return History(calendar=CAL, start=days[0], bars={"AAA": bars, "SPY": bars})


def test_w5_engine_held_part_claim_rounds_once():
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
    initial = BookState(as_of=date(2005, 2, 4), cash=D(295), positions={"AAA": D("0.5")},
                        prior_close_equity=D(300), peak_equity=D(300), deferred=(ent,))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 4), notice,
                                  ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),),
                                  (1, 0), initial))
    claims = [r.amount for r in result.final_state.receivables if r.kind == "cash_in_lieu"]
    assert claims == [D("0.06")]
    assert result.final_state.positions["AAA"] == D(0)


def test_w5_benchmark_held_part_claim_rounds_once():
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