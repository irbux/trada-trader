"""Step 4 tests: metrics, selection (T23, T26), benchmark (T60), report (T19, T50)."""

from __future__ import annotations

import json
import pytest
from datetime import date
from decimal import Decimal

from trada.backtest.benchmark import run_benchmark
from trada.backtest.engine import RunSpec, run_backtest
from trada.backtest.metrics import (UNDEFINED, excess_sharpe, max_drawdown, sharpe, total_return)
from trada.backtest.report import build_report, render_text
from trada.research.selection import VariantOutcome, round_half_even_6dp, select_winner
from tests.support.backtest import D, FIXED, calendar, flat_history, make_limits, make_prereg

CAL = calendar()


def test_sharpe_zero_variance_undefined():
    assert sharpe([0.0, 0.0, 0.0]) == UNDEFINED
    assert sharpe([]) == UNDEFINED
    assert isinstance(sharpe([0.01, -0.01, 0.02, 0.0]), float)


def test_excess_sharpe_missing_shv():
    assert excess_sharpe([0.01, 0.02], [0.001]) == "not_available"


def test_total_return_and_drawdown():
    assert total_return([100.0, 110.0]) == pytest.approx(0.1)
    assert max_drawdown([100.0, 120.0, 90.0, 110.0]) == pytest.approx(0.25)


def test_t26_round_half_even_6dp():
    assert round_half_even_6dp(1.2345675) == Decimal("1.234568")
    assert round_half_even_6dp(1.2345665) == Decimal("1.234566")


def test_t23_kill_cannot_win():
    outcomes = [
        VariantOutcome(1, [0.05, 0.05, 0.05], kill_latched=True, funding_latched=False),
        VariantOutcome(2, [0.01, 0.02, 0.01], kill_latched=False, funding_latched=False),
    ]
    result = select_winner(outcomes)
    assert result.winner == 2  # variant 1 has the higher score but latched
    assert not result.eligible[1]


def test_t23_funding_failure_cannot_win():
    outcomes = [
        VariantOutcome(1, [0.05, 0.05], kill_latched=False, funding_latched=True),
        VariantOutcome(2, [0.01, 0.02], kill_latched=False, funding_latched=False),
    ]
    assert select_winner(outcomes).winner == 2


def test_t23_all_latched_cannot_certify():
    outcomes = [VariantOutcome(n, [0.01, 0.02], True, False) for n in range(1, 7)]
    result = select_winner(outcomes)
    assert result.winner is None and result.cannot_certify
    assert len(outcomes) == 6  # all 6 count


def test_t26_tie_goes_to_grid_order():
    outcomes = [VariantOutcome(1, [0.01, 0.02, 0.01], False, False),
                VariantOutcome(2, [0.01, 0.02, 0.01], False, False)]
    assert select_winner(outcomes).winner == 1


def test_t26_zero_variance_cannot_win():
    outcomes = [VariantOutcome(1, [0.0, 0.0], False, False),
                VariantOutcome(2, [0.01, 0.02], False, False)]
    result = select_winner(outcomes)
    assert result.winner == 2 and result.scores[1] == UNDEFINED


def test_t60_benchmark_buys_max_quantity():
    hist = flat_history(CAL, ["SPY"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg(symbols=("SPY",))
    result = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 2, 8), pair=(1, 0))
    qty = result.final_positions.get("SPY", D(0))
    assert qty > D(0)
    # The buy fits the cash with costs and fees.
    cost = qty * D(100) * D("1.001")
    assert cost <= D(300)
    assert result.final_cash >= D(0)
    assert result.days[0].equity <= D(300)


def test_t60_benchmark_whole_mode():
    from trada.prereg import Sizing
    hist = flat_history(CAL, ["SPY"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg(symbols=("SPY",))
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    result = run_benchmark(hist, p, whole, start=date(2005, 2, 1), end=date(2005, 2, 8), pair=(1, 0))
    qty = result.final_positions.get("SPY", D(0))
    assert qty == D(2)  # whole shares: 2 * 100.1 = 200.2 <= 300, 3 would be 300.3 > 300


def _report():
    FIXED.weights = {"AAA": D("0.4")}
    hist = flat_history(CAL, ["AAA", "SPY"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg(symbols=("AAA",))
    spec = RunSpec(date(2005, 2, 1), date(2005, 2, 8),
                   ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),), (1, 0))
    strategy = run_backtest(hist, p, make_limits(), p.sizing, spec)
    bench = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 2, 8), pair=(1, 0))
    return build_report(strategy, bench, registration=p.id, registration_sha256=p.sha256,
                        variant=1, pair=(1, 0), source="synthetic", start="2005-02-01",
                        end="2005-02-08", initial_equity=D(300), costs_per_side_bps=D("10.0"),
                        synthetic=True)


def test_t19_byte_equal_json():
    a = json.dumps(_report(), sort_keys=True)
    b = json.dumps(_report(), sort_keys=True)
    assert a == b


def test_t50_report_text():
    text = render_text(_report())
    assert "SYNTHETIC DATA" in text
    assert "R11 coverage: not available, one feed" in text
    assert "not a certificate" in text
    assert "SPY buy-and-hold" in text