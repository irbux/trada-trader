"""The backtest runner: synthetic runs and the guarded real-data run (C.8, A.11).

A synthetic run reads no cache and no snapshot and writes no ledger record. A
real-data run needs the guard, the accepted vintage and the ledger; it is
restricted to the first training window and the pair (1, 0).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import trada.data
from trada.backtest.benchmark import run_benchmark
from trada.backtest.engine import RunSpec, run_backtest
from trada.backtest.report import build_report
from trada.config import Limits, TradaConfig
from trada.data.calendar import ExchangeCalendar, load_calendar
from trada.data.quality import run_quality_checks
from trada.data.synthetic import build_synthetic_history, load_fixture
from trada.prereg import Prereg, check_calendar
from trada.research.selection import VariantOutcome, select_winner

CALENDAR_PATH = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"


def load_default_calendar() -> ExchangeCalendar:
    return load_calendar(CALENDAR_PATH)


def _sizing_from_config(config: TradaConfig, prereg: Prereg):
    if config.sizing is None:
        return prereg.sizing
    from trada.prereg import Sizing
    return Sizing(config.sizing.headroom, config.sizing.rebalance_band, config.sizing.share_mode,
                  config.sizing.quantity_step, config.sizing.min_order_notional_usd,
                  prereg.sizing.mandatory)


def _param_schedule(prereg: Prereg, start: date, params: dict[str, int]):
    return ((start, params),)


def run_synthetic_variant(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                          fixture: dict, *, start: date, end: date, variant: int,
                          pair: tuple[int, int]) -> dict[str, Any]:
    history = build_synthetic_history(fixture, calendar, start=start, end=end)
    report = run_quality_checks(history, prereg.quality, required_start=start, required_end=end)
    if not report.ok:
        from trada.backtest.engine import BacktestError
        raise BacktestError(f"synthetic data quality: {[i.detail for i in report.issues]}")
    params = prereg.variant_params(variant)
    spec = RunSpec(start, end, _param_schedule(prereg, start, params), pair)
    result = run_backtest(history, prereg, limits, sizing, spec)
    bench = run_benchmark(history, prereg, sizing, start=start, end=end, pair=pair)
    return build_report(result, bench, registration=prereg.id, registration_sha256=prereg.sha256,
                        variant=variant, pair=pair, source="synthetic", start=start.isoformat(),
                        end=end.isoformat(), initial_equity=prereg.initial_equity_usd,
                        costs_per_side_bps=prereg.costs.per_side * Decimal(10000) * Decimal(pair[0]),
                        synthetic=True)


def run_synthetic_all(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                      fixture: dict, *, start: date, end: date,
                      pair: tuple[int, int]) -> dict[str, Any]:
    history = build_synthetic_history(fixture, calendar, start=start, end=end)
    outcomes: list[VariantOutcome] = []
    reports: dict[int, dict] = {}
    for number in range(1, prereg.trials + 1):
        params = prereg.variant_params(number)
        spec = RunSpec(start, end, _param_schedule(prereg, start, params), pair)
        result = run_backtest(history, prereg, limits, sizing, spec)
        reports[number] = result
        outcomes.append(VariantOutcome(number, [float(d.daily_return) for d in result.days],
                                       result.first_kill is not None,
                                       result.first_funding_failure is not None))
    selection = select_winner(outcomes)
    return {"reports": reports, "selection": selection}

def read_snapshot(snapshot_dir: Path, calendar: ExchangeCalendar, *, cutoff: date) -> "History":
    """Read a frozen research snapshot into a History, restricted to rows up to
    ``cutoff`` (the train-only restriction of A.11 / T77)."""
    import csv
    from trada.data.bars import Bar, History
    from trada.data.cache import BAR_COLUMNS, EVENT_COLUMNS, row_to_bar, rows_to_events
    bars: dict[str, tuple[Bar, ...]] = {}
    dividends: dict[str, tuple] = {}
    splits: dict[str, tuple] = {}
    terminations: dict[str, Any] = {}
    bars_dir = snapshot_dir / "bars"
    for path in sorted(bars_dir.glob("*.csv")):
        symbol = path.stem
        with path.open(newline="", encoding="utf-8") as handle:
            rows = [dict(r) for r in csv.DictReader(handle)]
        kept = [row_to_bar(r) for r in rows if r["date"] <= cutoff.isoformat()]
        bars[symbol] = tuple(kept)
    events_dir = snapshot_dir / "events"
    for path in sorted(events_dir.glob("*.csv")):
        symbol = path.stem
        with path.open(newline="", encoding="utf-8") as handle:
            rows = [dict(r) for r in csv.DictReader(handle)]
        kept = [r for r in rows if r["ex_date"] <= cutoff.isoformat()]
        divs, spl, terms = rows_to_events(symbol, kept)
        dividends[symbol] = divs
        splits[symbol] = spl
        if terms:
            terminations[symbol] = terms[0]
    start = min((b[0].day for b in bars.values() if b), default=cutoff)
    return History(calendar=calendar, start=start, bars=bars, dividends=dividends,
                   splits=splits, terminations=terminations)


def run_real_window(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                    snapshot_dir: Path, *, variant: int = 1) -> dict[str, Any]:
    """The first training window only, the pair (1, 0), rows up to 2011-02-01."""
    from datetime import date as _date
    cutoff = _date(2011, 2, 1)
    history = read_snapshot(snapshot_dir, calendar, cutoff=cutoff)
    report = run_quality_checks(history, prereg.quality, required_start=history.start,
                                required_end=cutoff)
    if not report.ok:
        from trada.backtest.engine import BacktestError
        raise BacktestError(f"snapshot quality: {[i.detail for i in report.issues]}")
    start = _date(2006, 2, 1)
    params = prereg.variant_params(variant)
    spec = RunSpec(start, cutoff, _param_schedule(prereg, start, params), (1, 0))
    result = run_backtest(history, prereg, limits, sizing, spec)
    bench = run_benchmark(history, prereg, sizing, start=start, end=cutoff, pair=(1, 0))
    return build_report(result, bench, registration=prereg.id, registration_sha256=prereg.sha256,
                        variant=variant, pair=(1, 0), source=prereg.data_source,
                        start=start.isoformat(), end=cutoff.isoformat(),
                        initial_equity=prereg.initial_equity_usd,
                        costs_per_side_bps=prereg.costs.per_side * Decimal(10000),
                        synthetic=False)
