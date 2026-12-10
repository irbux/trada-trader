"""Text and JSON report for a backtest run (design C.8, C.6).

The report prints the strategy next to the SPY buy-and-hold benchmark over the
same dates, the counts, the first kill, and "R11 coverage: not available, one
feed". The last line says the output is not a certificate. A synthetic run prints
SYNTHETIC DATA. Two runs with the same inputs give byte-equal JSON (T19). The
payload is canonical-safe: every metric is a 6-decimal string or a sentinel, so
the run digest is reproducible (R9/S11).
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Sequence

from trada.backtest.benchmark import BenchmarkResult
from trada.backtest.engine import BacktestResult
from trada.backtest.metrics import (NOT_AVAILABLE, cagr, daily_returns, excess_sharpe,
                                    format_metric, max_drawdown, mean, sharpe, total_return,
                                    turnover_per_year, volatility)

REPORT_SCHEMA = "trada/backtest-report/1"
METRIC_ROWS = ("sharpe_rf0", "excess_sharpe_shv", "total_return", "cagr", "volatility",
               "max_drawdown", "turnover_per_year", "costs_paid", "fees_paid",
               "mean_cash_weight", "cash_sessions_share")
TRADABILITY_ASSUMPTION = ("each universe symbol is tradable in the registered share mode on every session")
DAILY_BAR_LIMITATIONS = (
    "a daily bar does not show the time of the open; the fill is the open of the bar with the costs of A.4; "
    "no account check sees a price between two closes; history fills an order in full")


def _floats(values) -> list[float]:
    return [float(v) for v in values]


def strategy_metrics(result: BacktestResult, initial_equity: Decimal,
                     shv_returns: Sequence[float] | None = None) -> dict[str, Any]:
    equities = [float(initial_equity)] + _floats(d.equity for d in result.days)
    returns = _floats(d.daily_return for d in result.days)
    cash_weights = _floats(d.cash_weight for d in result.days)
    # R5 turnover: checked notionals at plan marks over pre-submission equity (S16).
    turnovers = _floats(d.turnover for d in result.days)
    n = len(result.days)
    return {
        "sharpe_rf0": sharpe(returns),
        "excess_sharpe_shv": (excess_sharpe(returns, shv_returns) if shv_returns is not None
                              else NOT_AVAILABLE),
        "total_return": total_return(equities),
        "cagr": cagr(equities),
        "volatility": volatility(returns),
        "max_drawdown": max_drawdown(equities),
        "turnover_per_year": turnover_per_year(turnovers),
        "costs_paid": float(result.costs_paid),
        "fees_paid": float(result.fees_paid),
        "mean_cash_weight": mean(cash_weights),
        "cash_sessions_share": (sum(1 for w in cash_weights if w >= 1.0) / n) if n else 0.0,
    }


def benchmark_metrics(result: BenchmarkResult, initial_equity: Decimal,
                      shv_returns: Sequence[float] | None = None) -> dict[str, Any]:
    equities = [float(initial_equity)] + _floats(d.equity for d in result.days)
    returns = daily_returns(equities)
    cash_weights = [float(d.cash / d.equity) if d.equity > 0 else 1.0 for d in result.days]
    turnovers = _floats(d.turnover for d in result.days)
    n = len(result.days)
    return {
        "sharpe_rf0": sharpe(returns),
        "excess_sharpe_shv": (excess_sharpe(returns, shv_returns) if shv_returns is not None
                              else NOT_AVAILABLE),
        "total_return": total_return(equities),
        "cagr": cagr(equities),
        "volatility": volatility(returns),
        "max_drawdown": max_drawdown(equities),
        "turnover_per_year": turnover_per_year(turnovers),
        "costs_paid": float(result.costs_paid),
        "fees_paid": float(result.fees_paid),
        "mean_cash_weight": mean(cash_weights),
        "cash_sessions_share": (sum(1 for w in cash_weights if w >= 1.0) / n) if n else 0.0,
    }


def build_report(strategy: BacktestResult, benchmark: BenchmarkResult, *,
                 registration: str, registration_sha256: str, variant: int,
                 pair: tuple[int, int], source: str, start: str, end: str,
                 initial_equity: Decimal, costs_per_side_bps: Decimal,
                 synthetic: bool, identity: dict | None = None,
                 ledger: dict | None = None,
                 shv_returns: Sequence[float] | None = None) -> dict[str, Any]:
    sm = strategy_metrics(strategy, initial_equity, shv_returns)
    bm = benchmark_metrics(benchmark, initial_equity, shv_returns)
    metrics: dict[str, Any] = {}
    for name in METRIC_ROWS:
        s, b = sm[name], bm[name]
        if isinstance(s, str) or isinstance(b, str):
            diff: str = NOT_AVAILABLE
        else:
            diff = format_metric(s - b)
        metrics[name] = {"strategy": format_metric(s), "benchmark": format_metric(b),
                         "difference": diff}
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "registration": registration,
        "registration_sha256": registration_sha256,
        "variant": variant,
        "pair": list(pair),
        "source": source,
        "synthetic": synthetic,
        "window": {"start": start, "end": end},
        "costs_per_side_bps": str(costs_per_side_bps),
        "initial_equity_usd": str(initial_equity),
        "metrics": metrics,
        "counts": dict(strategy.counters),
        "first_kill": ({"day": strategy.first_kill.day.isoformat(), "rule": strategy.first_kill.rule}
                       if strategy.first_kill else None),
        "first_funding_failure": (strategy.first_funding_failure.day.isoformat()
                                  if strategy.first_funding_failure else None),
        "r11_coverage": "not available, one feed",
        "tradability_assumption": TRADABILITY_ASSUMPTION,
        "daily_bar_limitations": DAILY_BAR_LIMITATIONS,
        "is_certificate": False,
    }
    if identity is not None:
        report["identity"] = identity
    if ledger is not None:
        report["ledger"] = ledger
    return report


def render_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    if report.get("synthetic"):
        lines.append("SYNTHETIC DATA")
    lines.append(f"registration {report['registration']} sha256 {report['registration_sha256']}")
    lines.append(f"variant {report['variant']} pair {report['pair']} source {report['source']}")
    lines.append(f"window {report['window']['start']} to {report['window']['end']}")
    lines.append(f"initial equity {report['initial_equity_usd']} USD")
    if report.get("identity"):
        lines.append(f"run identity {report['identity'].get('hash', '')}")
    # Vintage, snapshot and ledger are real-data fields supplied only by the guarded
    # research path (deferred to PR B). The synthetic runner never sets them, so these
    # lines stay empty here; they are kept for the future real-data format.
    if report.get("vintage") is not None:
        lines.append(f"vintage {report['vintage']} snapshot {report.get('snapshot_digest', '')} "
                     f"retrieved {report.get('retrieval_time', '')}")
    if report.get("ledger"):
        lines.append(f"ledger sequence {report['ledger'].get('sequence')} head {report['ledger'].get('head')}")
    lines.append("")
    lines.append(f"{'metric':<22}{'strategy':>16}{'SPY buy-and-hold':>20}{'difference':>16}")
    for name in METRIC_ROWS:
        row = report["metrics"][name]
        lines.append(f"{name:<22}{row['strategy']:>16}{row['benchmark']:>20}{row['difference']:>16}")
    lines.append("")
    counts = report["counts"]
    lines.append(f"rejected plans {counts.get('rejected_plans', 0)}  "
                 f"unfilled orders {counts.get('unfilled_orders', 0)}  "
                 f"halted sessions {counts.get('halted_sessions', 0)}")
    lines.append(f"halted by kill {counts.get('kill_halted_sessions', 0)}  "
                 f"halted by rejected plan {counts.get('rejected_plans', 0)}  "
                 f"halted by funding {counts.get('funding_halted_sessions', 0)}")
    lines.append(f"first kill {report['first_kill']}")
    lines.append(f"first funding failure {report['first_funding_failure']}")
    lines.append(f"tradability assumption: {report.get('tradability_assumption', TRADABILITY_ASSUMPTION)}")
    lines.append(f"daily-bar limitations: {report.get('daily_bar_limitations', DAILY_BAR_LIMITATIONS)}")
    lines.append("R11 coverage: not available, one feed")
    lines.append("This output is not a certificate.")
    return "\n".join(lines) + "\n"
