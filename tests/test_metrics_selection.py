"""Step 4 tests: metrics, selection (T23, T26), benchmark (T60), report (T19, T50)."""

from __future__ import annotations

import json
import statistics
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from trada.backtest.benchmark import run_benchmark
from trada.backtest.engine import BacktestError, run_backtest, RunSpec
from trada.backtest.metrics import (
    excess_sharpe,
    max_drawdown,
    sample_std,
    sharpe,
    total_return,
    UNDEFINED,
)
from trada.backtest.report import build_report, render_text
from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Dividend
from trada.prereg import load_registration
from trada.research.runner import _shv_returns, run_synthetic_all
from trada.research.selection import round_half_even_6dp, select_winner, VariantOutcome

from tests.support.backtest import calendar, D, FIXED, flat_history, make_limits, make_prereg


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
    def outcomes(kill_latched):
        return [
            VariantOutcome(1, [0.05, 0.04, 0.06], kill_latched=kill_latched, funding_latched=False),
            VariantOutcome(2, [0.01, 0.02, 0.01], kill_latched=False, funding_latched=False),
        ]
    assert select_winner(outcomes(False)).winner == 1  # the higher defined score wins
    result = select_winner(outcomes(True))
    assert result.winner == 2
    assert result.scores[1] != UNDEFINED and not result.eligible[1]


def test_t23_funding_failure_cannot_win():
    def outcomes(funding_latched):
        return [
            VariantOutcome(1, [0.05, 0.04, 0.06], kill_latched=False, funding_latched=funding_latched),
            VariantOutcome(2, [0.01, 0.02, 0.01], kill_latched=False, funding_latched=False),
        ]
    assert select_winner(outcomes(False)).winner == 1  # the higher defined score wins
    result = select_winner(outcomes(True))
    assert result.winner == 2
    assert result.scores[1] != UNDEFINED and not result.eligible[1]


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


SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)


def test_benchmark_greatest_affordable_quantity():
    from trada.backtest.benchmark import _max_quantity
    from trada.prereg import load_registration
    from pathlib import Path
    p = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    step = D("0.000001")
    qty = _max_quantity(D(300), D(20), D("0.001"), step, p.fees, D(1))
    assert qty == D("14.984515")  # the registered maximum, not zero
    # The next step is not affordable.
    from trada.fees import buy_fees
    bigger = qty + step
    assert bigger * D(20) * D("1.001") + buy_fees([(bigger, bigger * D(20))], p.fees, D(1)) > D(300)
    big = _max_quantity(D(300000), D(100), D("0.001"), step, p.fees, D(1))
    assert big > D(0)  # the fee search no longer gives up after 100 steps


def test_constant_returns_undefined_and_cannot_certify():
    from trada.backtest.metrics import sharpe, UNDEFINED
    from trada.research.selection import VariantOutcome, select_winner
    assert sharpe([0.000027] * 1260) == UNDEFINED
    outcomes = [VariantOutcome(n, [0.000027] * 100, False, False) for n in range(1, 7)]
    result = select_winner(outcomes)
    assert result.winner is None and result.cannot_certify


def test_report_payload_is_canonical_safe():
    from trada.canonical import canonical_dumps, hash_canonical
    FIXED.weights = {"AAA": D("0.4")}
    hist = flat_history(CAL, ["AAA", "SPY"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg(symbols=("AAA",))
    spec = RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0))
    strategy = run_backtest(hist, p, make_limits(), p.sizing, spec)
    from trada.backtest.benchmark import run_benchmark
    from trada.backtest.report import build_report
    bench = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 2, 8), pair=(1, 0))
    report = build_report(strategy, bench, registration=p.id, registration_sha256=p.sha256,
                          variant=1, pair=(1, 0), source="synthetic", start="2005-02-01",
                          end="2005-02-08", initial_equity=D(300), costs_per_side_bps=D("10.0"),
                          synthetic=True)
    # No float reaches the canonical serializer; the digest is reproducible.
    text = canonical_dumps(report)
    assert hash_canonical(report) == hash_canonical(report)
    assert isinstance(text, str)


def test_benchmark_reports_costs_and_turnover():
    from trada.backtest.benchmark import run_benchmark
    from trada.backtest.report import benchmark_metrics
    hist = flat_history(CAL, ["SPY"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg(symbols=("SPY",))
    bench = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 2, 8), pair=(1, 0))
    metrics = benchmark_metrics(bench, D(300))
    assert metrics["costs_paid"] > 0.0
    assert metrics["turnover_per_year"] > 0.0


def test_benchmark_receivables_carry_across_a_fold():
    from trada.backtest.benchmark import run_benchmark
    ex = date(2005, 2, 2)
    pay = date(2005, 2, 4)
    div = Dividend("SPY", ex, D(1), pay_date=pay, announced_on=date(2005, 1, 10),
                   evidence_kind="date_only")
    hist = flat_history(CAL, ["SPY"], date(2005, 1, 3), date(2005, 3, 3), price="100",
                        dividends={"SPY": (div,)})
    p = make_prereg(symbols=("SPY",))
    whole = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 3, 3), pair=(1, 0))
    first = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 2, 3), pair=(1, 0))
    second = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 4), end=date(2005, 3, 3),
                           pair=(1, 0), initial_state=first.final_state)
    assert second.final_state is not None
    assert abs(second.days[-1].equity - whole.days[-1].equity) < D("0.01")


def test_report_text_has_assumptions_and_kill_halt_count():
    from trada.backtest.report import build_report, render_text
    from trada.backtest.benchmark import run_benchmark
    FIXED.weights = {"AAA": D("0.4")}
    hist = flat_history(CAL, ["AAA", "SPY"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg(symbols=("AAA",))
    strategy = run_backtest(hist, p, make_limits(), p.sizing,
                            RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0)))
    bench = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 2, 8), pair=(1, 0))
    report = build_report(strategy, bench, registration=p.id, registration_sha256=p.sha256,
                          variant=1, pair=(1, 0), source="synthetic", start="2005-02-01",
                          end="2005-02-08", initial_equity=D(300), costs_per_side_bps=D("10.0"),
                          synthetic=True)
    text = render_text(report)
    assert "excess_sharpe_shv" in text
    assert "tradability assumption" in text
    assert "daily-bar limitations" in text
    assert "halted by kill" in text


def test_nearly_constant_variance_is_stable():
    # Adjacent floats near a 1% return: the sample deviation matches the stable
    # standard-library reference, not a rounded-mean artifact (R21/S15). The old
    # rounded-mean calculation gave sqrt(2) times the reference here.
    import math
    a = 0.01
    b = math.nextafter(a, math.inf)
    values = [a, b] * 630
    assert sample_std(values) == pytest.approx(statistics.stdev(values), rel=1e-9, abs=0)


def test_tiny_distinct_values_give_a_defined_sharpe():
    # Distinct inputs 1e-180 and 2e-180 must not underflow to an undefined Sharpe
    # (R21/S15). Exactly constant inputs stay undefined.
    assert sharpe([1e-180, 2e-180]) != UNDEFINED
    assert sharpe([0.000027] * 1260) == UNDEFINED


def test_complete_shv_window_supplies_the_excess_metric():
    # A seeded window with complete SHV coverage (including the preceding close)
    # supplies the excess Sharpe; an incomplete window stays not_available (R18/S13).
    from trada.research.runner import run_synthetic_variant
    from trada.prereg import load_registration
    from pathlib import Path
    prereg = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    symbols = list(prereg.symbols) + [prereg.risk_free_proxy]
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    report = run_synthetic_variant(prereg, make_limits(allowed_symbols=tuple(symbols)),
                                   prereg.sizing, CAL, fixture,
                                   start=date(2007, 1, 3), end=date(2008, 6, 30),
                                   variant=1, pair=(1, 0))
    assert report["metrics"]["excess_sharpe_shv"]["strategy"] != "not_available"
    assert report["metrics"]["excess_sharpe_shv"]["benchmark"] != "not_available"


PREREG_PATH = __import__("pathlib").Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml"


def test_unregistered_pair_rejected_even_with_no_winner():
    # A declining fixture has no winner, but the unregistered pair 99,9 must still be
    # rejected before selection runs (R10).
    prereg = load_registration(PREREG_PATH)
    symbols = list(prereg.symbols) + [prereg.risk_free_proxy]
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
               "base_price": "100", "drift_bps": "-5", "vol_bps": "10"}
    with pytest.raises(BacktestError):
        run_synthetic_all(prereg, make_limits(allowed_symbols=tuple(symbols)), prereg.sizing,
                          CAL, fixture, start=date(2007, 1, 3), end=date(2008, 6, 30), pair=(99, 9))


def test_all_variants_json_is_one_object(tmp_path, capsys):
    from trada.cli import main
    repo = __import__("pathlib").Path(__file__).resolve().parent.parent
    fixture = tmp_path / "f.json"
    symbols = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD", "SHV"]
    fixture.write_text(json.dumps({"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
                                   "base_price": "100", "drift_bps": "2", "vol_bps": "50"}))
    code = main(["--config", str(repo / "config" / "trada.toml"), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--synthetic", str(fixture), "--start", "2007-01-03", "--end", "2008-06-30",
                 "--variant", "all", "--pair", "1,0", "--json"])
    out = capsys.readouterr().out
    assert code == 0
    obj = json.loads(out)  # a single parseable JSON object
    assert len(obj["selection"]["variants"]) == 6
    assert "winner" in obj["selection"]
    assert obj["stress"] is None


def test_unpriced_shv_predecessor_gives_no_return():
    # A no-trade predecessor with no earlier valid close must not supply a fictitious
    # 9900% return from the index seed; the comparison is unavailable (SME7).
    prereg = load_registration(PREREG_PATH)
    shv = prereg.risk_free_proxy
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    bars = (Bar(days[0], "no_trade"),
            regular_bar(days[1], D(100), D(100), D(100), D(100)),
            regular_bar(days[2], D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=days[0], bars={shv: bars})
    record_days = (SimpleNamespace(day=days[1]), SimpleNamespace(day=days[2]))
    assert _shv_returns(hist, prereg, CAL, record_days) is None


REPO = Path(__file__).resolve().parent.parent


def test_json_gives_the_registered_comparison_score(tmp_path, capsys):
    from trada.cli import main
    symbols = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD", "SHV"]
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
                                   "base_price": "100", "drift_bps": "2", "vol_bps": "50"}))
    code = main(["--config", str(REPO / "config" / "trada.toml"), "backtest",
                 "--prereg", str(PREREG_PATH), "--synthetic", str(fixture),
                 "--start", "2007-01-03", "--end", "2008-06-30",
                 "--variant", "all", "--pair", "1,0", "--json"])
    obj = json.loads(capsys.readouterr().out)
    assert code == 0
    for variant in obj["selection"]["variants"]:
        assert "comparison_score" in variant
        if variant["eligible"]:
            expected = round_half_even_6dp(float(variant["score"]))
            assert D(variant["comparison_score"]) == expected
            assert len(variant["comparison_score"].split(".")[1]) == 6
