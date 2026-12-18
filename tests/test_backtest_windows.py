"""Backtest windows: warm-up, first eligible session, first rebalance and the cash book."""

import json
from datetime import date
from pathlib import Path

import pytest

from trada.backtest.engine import BacktestError, run_backtest, RunSpec
from trada.data.synthetic import build_synthetic_history
from trada.prereg import load_registration
from trada.research.runner import run_synthetic_variant

from tests.support.backtest import calendar, D, flat_history, make_limits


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


def test_valid_window_before_first_rebalance_reports_the_cash_book(tmp_path, capsys):
    # Both windows start after eligibility (2006-02-01) and end before the next
    # monthly rebalance. The book stays in cash: exit 0 and a fully cash share (X1).
    for start, end in WINDOWS:
        code, out = _cli(tmp_path, capsys, start, end, "1")
        assert code == 0, (start, end)
        obj = json.loads(out)
        assert obj["metrics"]["cash_sessions_share"]["strategy"] == "1.000000"


def test_all_variants_window_before_first_rebalance_exits_zero(tmp_path, capsys):
    # The same windows with --variant all exit 0 and give the selection object (X1).
    for start, end in WINDOWS:
        code, out = _cli(tmp_path, capsys, start, end, "all")
        assert code == 0, (start, end)
        obj = json.loads(out)
        assert "selection" in obj


def test_engine_cash_book_when_window_ends_before_first_rebalance():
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


def test_insufficient_warmup_is_rejected():
    # A three-session synthetic window cannot warm up the registered grid: the run
    # is rejected, not a zero-trade success (R19/T14).
    from trada.prereg import load_registration
    from pathlib import Path
    prereg = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    hist = flat_history(CAL, list(prereg.symbols), date(2005, 1, 3), date(2005, 1, 5), price="100")
    with pytest.raises(BacktestError):
        run_backtest(hist, prereg, make_limits(allowed_symbols=prereg.symbols), prereg.sizing,
                     RunSpec(date(2005, 1, 3), date(2005, 1, 5),
                             ((date(2005, 1, 3), prereg.variant_params(1)),), (1, 0)))


def test_invalid_iso_start_is_a_usage_error(tmp_path, capsys):
    import json
    from trada.cli import main
    repo = __import__("pathlib").Path(__file__).resolve().parent.parent
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"schema": "trada/synthetic/1", "seed": 7,
                                   "symbols": ["SPY"], "base_price": "100",
                                   "drift_bps": "2", "vol_bps": "50"}))
    code = main(["--config", str(repo / "config" / "trada.toml"), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--synthetic", str(fixture), "--start", "not-a-date", "--end", "2006-06-30",
                 "--variant", "1"])
    capsys.readouterr()
    assert code == 64


def test_synthetic_window_invests_from_the_first_month_start():
    # A rising fixture requested 2007-01-03..2008-06-30 invests from the first
    # month-start, not after a cash warm-up inside the window. The fully-cash session
    # share is near zero (R19). The old runner generated one prior session and left
    # ~13 months of cash in the scored period.
    prereg = load_registration(PREREG_PATH)
    symbols = list(prereg.symbols) + [prereg.risk_free_proxy]
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
               "base_price": "100", "drift_bps": "5", "vol_bps": "10"}
    report = run_synthetic_variant(prereg, make_limits(allowed_symbols=tuple(symbols)),
                                   prereg.sizing, CAL, fixture,
                                   start=date(2007, 1, 3), end=date(2008, 6, 30),
                                   variant=1, pair=(1, 0))
    cash_share = float(report["metrics"]["cash_sessions_share"]["strategy"])
    assert cash_share < 0.1


def test_early_window_is_refused(tmp_path, capsys):
    # 2005-07-01..2006-06-30 has only 125 prior sessions. T14 refuses it; the warm-up
    # is never scored (B2). The public CLI exits 7.
    from trada.cli import main
    symbols = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"]
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
                                   "base_price": "100", "drift_bps": "2", "vol_bps": "50"}))
    code = main(["--config", str(REPO / "config" / "trada.toml"), "backtest",
                 "--prereg", str(PREREG_PATH), "--synthetic", str(fixture),
                 "--start", "2005-07-01", "--end", "2006-06-30", "--variant", "1"])
    capsys.readouterr()
    assert code == 7


def test_warm_window_trades_on_its_first_scored_day():
    # The 2007-01-03 window has the full common warm-up and trades on its first
    # scored day (B2 guard; this also holds on 64e9ed5).
    from trada.research.runner import _warmup_start
    prereg = load_registration(PREREG_PATH)
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": list(prereg.symbols),
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    start = date(2007, 1, 3)
    hist_start = _warmup_start(prereg, CAL, start)
    hist = build_synthetic_history(fixture, CAL, start=hist_start, end=date(2008, 6, 30))
    result = run_backtest(hist, prereg, make_limits(allowed_symbols=prereg.symbols,
                                                    max_weight_per_symbol="1.0"),
                          prereg.sizing,
                          RunSpec(start, date(2008, 6, 30), ((start, prereg.variant_params(1)),),
                                  (1, 0)))
    assert result.trades and result.trades[0].day == start


def _limits(prereg):
    return make_limits(allowed_symbols=prereg.symbols, max_weight_per_symbol="1.0")


def test_cli_refuses_starts_before_the_first_eligible_session(tmp_path, capsys):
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


def test_warm_up_boundary_counts_closes_before_the_window():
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


def test_all_six_variants_trade_on_the_first_eligible_session():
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
