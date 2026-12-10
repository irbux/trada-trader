"""The backtest runner: synthetic runs and the guarded real-data run (C.8, A.11).

A synthetic run reads no cache and no snapshot and writes no ledger record. A
real-data run needs the guard, the accepted vintage and the ledger; it is
restricted to the first training window and the pair (1, 0). The engine gets a
physically bounded, verified training input: later rows are never materialized.
"""

from __future__ import annotations

import csv
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import trada.data
from trada.backtest.benchmark import run_benchmark
from trada.backtest.engine import VALID_PAIRS, BacktestError, RunSpec, run_backtest
from trada.backtest.report import build_report
from trada.config import Limits, TradaConfig
from trada.data.bars import Bar, History, total_return_series
from trada.data.cache import BAR_COLUMNS, EVENT_COLUMNS, row_to_bar, rows_to_events
from trada.data.calendar import ExchangeCalendar, load_calendar
from trada.data.quality import Resolution, run_quality_checks
from trada.data.synthetic import build_synthetic_history, load_fixture
from trada.prereg import Prereg, check_calendar
from trada.research.selection import VariantOutcome, select_winner

CALENDAR_PATH = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"
BASELINE_PAIR = (1, 0)
TRAIN_CUTOFF = date(2011, 2, 1)
TRAIN_START = date(2006, 2, 1)


def load_default_calendar() -> ExchangeCalendar:
    return load_calendar(CALENDAR_PATH)


def _validate_pair(prereg: Prereg, pair: tuple[int, int]) -> None:
    """Validate the requested cost/delay pair before any run or selection (R10)."""
    if pair not in VALID_PAIRS:
        raise BacktestError(f"pair {pair} is not registered")
    if tuple(pair) not in prereg.walk_forward["stress_pairs"]:
        raise BacktestError(f"pair {pair} is not in the registration")


def _warmup_start(prereg: Prereg, calendar: ExchangeCalendar, start: date) -> date:
    """The history start for a synthetic run: the registered data start, so the
    common warm-up is the registered prefix and ends at a fixed month-end close
    (A.6, T14, W1). The engine refuses a scored window that starts before the
    session after that close, so the warm-up is never scored."""
    return calendar.start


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


def _shv_returns(history: History, prereg: Prereg, calendar: ExchangeCalendar,
                 days: tuple) -> list[float] | None:
    """The risk-free proxy daily total returns aligned by session with the run days
    (A.9, R18/S13). Returns None when coverage is incomplete (e.g. train-1 before
    SHV inception), so the report shows not_available rather than a partial value."""
    shv = prereg.risk_free_proxy
    bars = history.bars_of(shv)
    if not bars or not days:
        return None
    tr = total_return_series(bars, history.dividends.get(shv, ()), history.splits.get(shv, ()))
    tr_by_day = {bar.day: tr[i] for i, bar in enumerate(bars)}
    out: list[float] = []
    for record in days:
        e = record.day
        d = calendar.session_before(e)
        if d is None or e not in tr_by_day or d not in tr_by_day or tr_by_day[d] <= 0:
            return None
        # The preceding close must be a verifiable mark, not the index seed of an
        # unpriced opening observation (SME should-fix 7).
        bar_d = history.bar_on(shv, d)
        if bar_d is None or not bar_d.valid_close:
            return None
        out.append(float(tr_by_day[e] / tr_by_day[d] - Decimal(1)))
    return out


def run_synthetic_variant(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                          fixture: dict, *, start: date, end: date, variant: int,
                          pair: tuple[int, int]) -> dict[str, Any]:
    # Build from the common warm-up before the window so the scored period begins at
    # the first month-start and the risk-free proxy has its preceding close (R19, R18).
    _validate_pair(prereg, pair)
    hist_start = _warmup_start(prereg, calendar, start)
    history = build_synthetic_history(fixture, calendar, start=hist_start, end=end)
    _quality(history, prereg, required_start=hist_start, required_end=end)
    result = _run_variant(history, prereg, limits, sizing, calendar,
                          start=start, end=end, variant=variant, pair=pair)
    bench = run_benchmark(history, prereg, sizing, start=start, end=end, pair=pair)
    shv = _shv_returns(history, prereg, calendar, result.days)
    return build_report(result, bench, registration=prereg.id, registration_sha256=prereg.sha256,
                        variant=variant, pair=pair, source="synthetic", start=start.isoformat(),
                        end=end.isoformat(), initial_equity=prereg.initial_equity_usd,
                        costs_per_side_bps=prereg.costs.per_side * Decimal(10000) * Decimal(pair[0]),
                        synthetic=True, shv_returns=shv)


def run_synthetic_all(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                      fixture: dict, *, start: date, end: date,
                      pair: tuple[int, int]) -> dict[str, Any]:
    """Run all six variants. Selection always uses the baseline (1, 0) training
    returns; the requested stress pair is evaluated with that same winner (A.5, A.6,
    R10/S1). Returns the selection and, for a stress pair, the winner's stress report."""
    _validate_pair(prereg, pair)
    hist_start = _warmup_start(prereg, calendar, start)
    history = build_synthetic_history(fixture, calendar, start=hist_start, end=end)
    _quality(history, prereg, required_start=hist_start, required_end=end)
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


def read_snapshot(snapshot_dir: Path, calendar: ExchangeCalendar, *, cutoff: date,
                  files: list[dict] | None = None) -> History:
    """Read a frozen research snapshot into a History, physically restricted to rows
    up to ``cutoff`` (A.11 / T77). Later rows are never materialized. ``files`` is the
    verified manifest file set from the guard; without it the manifest is read."""
    import json
    if files is None:
        manifest = json.loads((snapshot_dir / "manifest.json").read_text("utf-8"))
        files = manifest["files"]
    cutoff_text = cutoff.isoformat()
    bars: dict[str, tuple[Bar, ...]] = {}
    dividends: dict[str, tuple] = {}
    splits: dict[str, tuple] = {}
    terminations: dict[str, Any] = {}
    for entry in files:
        symbol, kind = entry["symbol"], entry["kind"]
        path = snapshot_dir / kind / f"{symbol}.csv"
        columns = BAR_COLUMNS if kind == "bars" else EVENT_COLUMNS
        with path.open(newline="", encoding="utf-8") as handle:
            reader = csv.DictReader(handle)
            if tuple(reader.fieldnames or ()) != columns:
                raise BacktestError(f"{symbol} {kind}: wrong columns")
            if kind == "bars":
                kept = tuple(row_to_bar(r) for r in reader if r["date"] <= cutoff_text)
                bars[symbol] = kept
            else:
                kept_rows = [r for r in reader if r["ex_date"] <= cutoff_text]
                divs, spl, terms = rows_to_events(symbol, kept_rows)
                dividends[symbol] = divs
                splits[symbol] = spl
                if terms:
                    terminations[symbol] = terms[0]
    start = min((b[0].day for b in bars.values() if b), default=cutoff)
    return History(calendar=calendar, start=start, bars=bars, dividends=dividends,
                   splits=splits, terminations=terminations)


def run_real_window(prereg: Prereg, limits: Limits, sizing, calendar: ExchangeCalendar,
                    snapshot_dir: Path, *, variant: int = 1,
                    resolutions: tuple[Resolution, ...] = (),
                    files: list[dict] | None = None,
                    history: History | None = None) -> dict[str, Any]:
    """The first training window only, the pair (1, 0), rows up to 2011-02-01.
    ``history`` is the guard's verified, bounded input (R-8); when given, no file is
    opened again. Without it the snapshot is read (used by direct tests)."""
    if history is None:
        history = read_snapshot(snapshot_dir, calendar, cutoff=TRAIN_CUTOFF, files=files)
    _quality(history, prereg, required_start=prereg.history_start, required_end=TRAIN_CUTOFF,
             resolutions=resolutions)
    params = prereg.variant_params(variant)
    spec = RunSpec(TRAIN_START, TRAIN_CUTOFF, _param_schedule(calendar, TRAIN_START, params), (1, 0))
    result = run_backtest(history, prereg, limits, sizing, spec)
    bench = run_benchmark(history, prereg, sizing, start=TRAIN_START, end=TRAIN_CUTOFF, pair=(1, 0))
    # Fold 1 starts before SHV exists: the report shows the rate-0 value only (A.9).
    report = build_report(result, bench, registration=prereg.id, registration_sha256=prereg.sha256,
                          variant=variant, pair=(1, 0), source=prereg.data_source,
                          start=TRAIN_START.isoformat(), end=TRAIN_CUTOFF.isoformat(),
                          initial_equity=prereg.initial_equity_usd,
                          costs_per_side_bps=prereg.costs.per_side * Decimal(10000),
                          synthetic=False)
    outcome = VariantOutcome(variant, [float(d.daily_return) for d in result.days],
                             result.first_kill is not None, result.first_funding_failure is not None)
    return report, outcome
