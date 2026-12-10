"""Regression test for PR #6 tiny fix X1 on top of cd78c0a.

A valid window that starts after the warm-up end and ends before its first monthly
rebalance must run and report the cash book (T15), not exit 7. The eligibility
check still refuses every start before the first eligible session (W1).
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from trada.backtest.engine import BacktestError, RunSpec, run_backtest
from trada.data.synthetic import build_synthetic_history
from trada.prereg import load_registration
from tests.support.backtest import D, calendar, make_limits

CAL = calendar()
REPO = Path(__file__).resolve().parent.parent
PREREG_PATH = REPO / "prereg" / "base-trend-001.toml"
SYMBOLS = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"]
FIXTURE = {"schema": "trada/synthetic/1", "seed": 7, "symbols": SYMBOLS,
           "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
WINDOWS = (("2006-02-02", "2006-02-10"), ("2007-03-05", "2007-03-09"))


def _cli(tmp_path, capsys, start, end, variant):
    from trada.cli import main
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps(FIXTURE))
    code = main(["--config", str(REPO / "config" / "trada.toml"), "backtest",
                 "--prereg", str(PREREG_PATH), "--synthetic", str(fixture),
                 "--start", start, "--end", end, "--variant", variant, "--json"])
    out = capsys.readouterr().out
    return code, out


def test_x1_valid_window_before_first_rebalance_reports_the_cash_book(tmp_path, capsys):
    # Both windows start after eligibility (2006-02-01) and end before the next
    # monthly rebalance. The book stays in cash: exit 0 and a fully cash share (X1).
    for start, end in WINDOWS:
        code, out = _cli(tmp_path, capsys, start, end, "1")
        assert code == 0, (start, end)
        obj = json.loads(out)
        assert obj["metrics"]["cash_sessions_share"]["strategy"] == "1.000000"


def test_x1_all_variants_window_before_first_rebalance_exits_zero(tmp_path, capsys):
    # The same windows with --variant all exit 0 and give the selection object (X1).
    for start, end in WINDOWS:
        code, out = _cli(tmp_path, capsys, start, end, "all")
        assert code == 0, (start, end)
        obj = json.loads(out)
        assert "selection" in obj


def test_x1_engine_cash_book_when_window_ends_before_first_rebalance():
    # At the engine level, an empty target schedule after eligibility is a cash book,
    # not missing history. An earlier start is still refused (X1, W1).
    prereg = load_registration(PREREG_PATH)
    hist = build_synthetic_history(FIXTURE, CAL, start=date(2005, 1, 3), end=date(2006, 3, 31))
    limits = make_limits(allowed_symbols=prereg.symbols, max_weight_per_symbol="1.0")
    result = run_backtest(hist, prereg, limits, prereg.sizing,
                          RunSpec(date(2006, 2, 2), date(2006, 2, 10),
                                  ((date(2006, 2, 1), prereg.variant_params(1)),), (1, 0)))
    assert not result.trades
    assert result.days and all(d.cash_weight == D(1) for d in result.days)
    with pytest.raises(BacktestError):
        run_backtest(hist, prereg, limits, prereg.sizing,
                     RunSpec(date(2006, 1, 3), date(2006, 2, 10),
                             ((date(2006, 1, 3), prereg.variant_params(1)),), (1, 0)))