"""The synthetic backtest runner (C.8).

A synthetic run reads no cache and no snapshot and writes no ledger record. It
builds a seeded history, runs the engine and the SPY benchmark, and reports. The
selection over all six variants uses the baseline pair (1, 0) training returns
(A.5, A.6); a stress pair is evaluated with that same winner.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import trada.data
from trada.backtest.benchmark import run_benchmark
from trada.backtest.engine import BacktestError, RunSpec, run_backtest
from trada.backtest.report import build_report
from trada.config import Limits, TradaConfig
from trada.data.bars import History
from trada.data.calendar import ExchangeCalendar, load_calendar
from trada.data.quality import Resolution, run_quality_checks
from trada.data.synthetic import build_synthetic_history, load_fixture
from trada.prereg import Prereg, check_calendar
from trada.research.selection import VariantOutcome, select_winner

CALENDAR_PATH = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"
BASELINE_PAIR = (1, 0)


def load_default_calendar() -> ExchangeCalendar:
    return load_calendar(CALENDAR_PATH)


def _sizing_from_config(config: TradaConfig, prereg: Prereg):
    if config.sizing is None:
        return prereg.sizing
    from trada.prereg import Sizing
    return Sizing(config.sizing.headroom, config.sizing.rebalance_band, config.sizing.share_mode,
                  config.sizing.quantity_step, config.sizing.min_order_notional_usd,
                  prereg.sizing.mandatory)


def _param_schedule(calendar: ExchangeCalendar, start: date, params: dict[str, int]):
    """A parameter change takes effect at a month-start session (C.5, R20)."""
    sessions = calendar.sessions_between(start, calendar.end)
    month_start = next((d for d in sessions if calendar.is_month_start(d)), start)
    return ((month_start, params),)


def _quality(history: History, prereg: Prereg, *, required_start: date, required_end: date,
             resolutions: tuple[Resolution, ...] = ()) -> None:
    report = run_quality_checks(history, prereg.quality, required_start=required_start,
                                required_end=required_end, required_symbols=prereg.symbols)
    unresolved = report.unresolved(resolutions)
    if not report.field_definitions_ok or unresolved:
        raise BacktestError(f"data quality: {[i.detail for i in unresolved]}")


def _run_variant(history: History, prereg: Prereg, limits: Limits, sizing,
                 calendar: ExchangeCalendar, *, start: date, end: date, variant: int,
                 pair: tuple[int, int]):
    params = prereg.variant_params(variant)
    spec = RunSpec(start, end, _param_schedule(calendar, start, params), pair)
    return run_backtest(history, prereg, limits, sizing, spec)


def run_synthetic_variant(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                          fixture: dict, *, start: date, end: date, variant: int,
                          pair: tuple[int, int]) -> dict[str, Any]:
    history = build_synthetic_history(fixture, calendar, start=start, end=end)
    _quality(history, prereg, required_start=start, required_end=end)
    result = _run_variant(history, prereg, limits, sizing, calendar,
                          start=start, end=end, variant=variant, pair=pair)
    bench = run_benchmark(history, prereg, sizing, start=start, end=end, pair=pair)
    return build_report(result, bench, registration=prereg.id, registration_sha256=prereg.sha256,
                        variant=variant, pair=pair, source="synthetic", start=start.isoformat(),
                        end=end.isoformat(), initial_equity=prereg.initial_equity_usd,
                        costs_per_side_bps=prereg.costs.per_side * Decimal(10000) * Decimal(pair[0]),
                        synthetic=True)


def run_synthetic_all(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                      fixture: dict, *, start: date, end: date,
                      pair: tuple[int, int]) -> dict[str, Any]:
    """Run all six variants. Selection always uses the baseline (1, 0) training
    returns; the requested stress pair is evaluated with that same winner (A.5, A.6,
    R10/S1). Returns the selection and, for a stress pair, the winner's stress report."""
    history = build_synthetic_history(fixture, calendar, start=start, end=end)
    _quality(history, prereg, required_start=start, required_end=end)
    baseline: list[VariantOutcome] = []
    for number in range(1, prereg.trials + 1):
        result = _run_variant(history, prereg, limits, sizing, calendar,
                              start=start, end=end, variant=number, pair=BASELINE_PAIR)
        baseline.append(VariantOutcome(number, [float(d.daily_return) for d in result.days],
                                       result.first_kill is not None,
                                       result.first_funding_failure is not None))
    selection = select_winner(baseline)
    stress_report = None
    if pair != BASELINE_PAIR and selection.winner is not None:
        stress_report = run_synthetic_variant(prereg, limits, sizing, calendar, fixture,
                                              start=start, end=end, variant=selection.winner,
                                              pair=pair)
    return {"selection": selection, "stress_report": stress_report}