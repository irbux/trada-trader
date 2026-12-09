"""The synthetic backtest CLI (T50): single variant, all-variant selection, mid-month start."""

from __future__ import annotations

import json
from pathlib import Path

from trada.cli import main
from tests.support.backtest import calendar

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / "config" / "trada.toml"
PREREG = REPO / "prereg" / "base-trend-001.toml"
CAL = calendar()


def _fixture(tmp_path):
    symbols = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"]
    doc = {"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
           "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(doc))
    return path


def test_t50_synthetic_backtest_cli(tmp_path, capsys):
    fixture = _fixture(tmp_path)
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--synthetic", str(fixture), "--start", "2007-01-03", "--end", "2008-06-30",
                 "--variant", "1"])
    out = capsys.readouterr().out
    assert code == 0
    assert "SYNTHETIC DATA" in out
    assert "SPY buy-and-hold" in out
    assert "not a certificate" in out


def test_t50_synthetic_all_variants(tmp_path, capsys):
    fixture = _fixture(tmp_path)
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--synthetic", str(fixture), "--start", "2007-01-03", "--end", "2008-06-30",
                 "--variant", "all"])
    out = capsys.readouterr().out
    assert code == 0
    assert "variant 6" in out
    assert "winner:" in out


def test_r20_synthetic_mid_month_start_runs(tmp_path, capsys):
    # A valid mid-month start uses a month-start parameter schedule, not the start
    # date itself, so the run completes instead of refusing (R20).
    fixture = _fixture(tmp_path)
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--synthetic", str(fixture), "--start", "2007-01-10", "--end", "2008-06-30",
                 "--variant", "1"])
    out = capsys.readouterr().out
    assert code == 0, out