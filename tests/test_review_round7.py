"""Regression tests for PR #6 extra fix round (owner-approved after the review limit).

Each test targets a finding of the final re-review (R) and SME re-check (S) at
4f9aa5f. Corporate-action rulings Q-A, Q-B and Q-C come from the coordinator and
are recorded as departures in the report. Tests that pin already-correct behavior
(the full T1 causal test) are noted as passing on 4f9aa5f.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from trada.backtest.engine import (BacktestError, BookState, RunSpec, run_backtest,
                                   _pending_with_fees)
from trada.backtest.benchmark import run_benchmark
from trada.data.bars import Bar, History, regular_bar
from trada.data.cache import (BAR_COLUMNS, CacheError, PinnedReader, _csv_bytes,
                              bar_content_digest, bar_to_row, event_content_digest,
                              events_to_rows, generation_digest)
from trada.data.events import Dividend, EventError, Split, Termination
from trada.data.quality import Resolution, run_quality_checks
from trada.data.synthetic import build_synthetic_history
from trada.fees import buy_fees
from trada.prereg import Sizing, load_registration
from trada.research.runner import (_shv_returns, run_synthetic_all, run_synthetic_variant)
from trada.sizing import PendingIntent, cut_to_book, size_plan
from trada.strategy.base import compute_weights, get_strategy
from tests.support.backtest import D, FIXED, calendar, make_limits, make_prereg

CAL = calendar()
SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)
PREREG_PATH = __import__("pathlib").Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml"


def _whole(p):
    return Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)


# --- F1 / R6/R7 / SME4: notice posting never falls back to the ex-date ------------

def test_f1_dividend_notice_beyond_calendar_never_posts():
    # A dividend whose notice is beyond the calendar's last session never posts in the
    # run; it does not fall back to the historical ex-date (R6/R7, SME4, Q-A).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2027, 11, 1), date(2027, 12, 31))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    div = Dividend("AAA", date(2027, 12, 27), D(10), pay_date=date(2027, 12, 30),
                   announced_on=date(2028, 1, 3), evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, dividends={"AAA": (div,)})
    p = make_prereg()
    initial = BookState(as_of=date(2027, 12, 17), cash=D(0), positions={"AAA": D(1)},
                        prior_close_equity=D(100), peak_equity=D(100))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2027, 12, 20), date(2027, 12, 31), SCHED, (1, 0), initial))
    assert not any(r.kind == "dividend" for r in result.final_state.receivables)
    assert any(e.kind == "dividend" and e.posting_session is None for e in result.final_state.deferred)


def test_f1_settlement_without_notice_date_stops_the_run():
    # A documented settlement (flag, pay date, amount) with no notice date is missing
    # terms: the run stops with a BacktestError, exit 7 (Q-A, SME4).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 8), cash_in_lieu_amount=D(4))
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, splits={"AAA": (split,)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, make_limits(), _whole(p),
                     RunSpec(date(2005, 2, 2), date(2005, 2, 10), SCHED, (1, 0), initial))


def test_f1_settlement_notice_beyond_calendar_keeps_the_residual():
    # A settlement notice beyond the calendar never posts; the residual stays in the
    # position as shares to the end, with no ex-date fallback (Q-A, R6/R7).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2027, 11, 1), date(2027, 12, 31))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", date(2027, 12, 27), D(1), D(4), announced_on=date(2027, 12, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2027, 12, 30), cash_in_lieu_amount=D(4),
                  cash_in_lieu_announced_on=date(2028, 1, 3), cash_in_lieu_evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, splits={"AAA": (split,)})
    p = make_prereg()
    initial = BookState(as_of=date(2027, 12, 17), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(date(2027, 12, 20), date(2027, 12, 31), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D("0.75")
    assert not any(r.kind == "cash_in_lieu" for r in result.final_state.receivables)


# --- F2 / R7 / SME1: settlement rate, carried residual, no double count -----------

def _two_split_history(settlement: bool):
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    ex1, ex2 = date(2005, 2, 2), date(2005, 2, 3)
    bars = []
    for d in days:
        price = D(10) if d < ex1 else (D(40) if d < ex2 else D(20))
        bars.append(regular_bar(d, price, price, price, price))
    split1 = Split("AAA", ex1, D(1), D(4), announced_on=date(2005, 1, 10),
                   evidence_kind="date_only", cash_in_lieu=settlement,
                   cash_in_lieu_pay_date=date(2005, 2, 8) if settlement else None,
                   cash_in_lieu_amount=D(40) if settlement else None,
                   cash_in_lieu_announced_on=date(2005, 2, 8) if settlement else None,
                   cash_in_lieu_evidence_kind="date_only" if settlement else None)
    split2 = Split("AAA", ex2, D(2), D(1), announced_on=date(2005, 1, 10), evidence_kind="date_only")
    return History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars)},
                   splits={"AAA": (split1, split2)})


def test_f2_second_split_does_not_double_count_the_residual():
    # 3 shares at 10 USD (270 cash) -> 1-for-4 reverse leaves 0.75 at 40 -> 2-for-1
    # leaves 1.5 at 20 before the notice. The claim is the frozen residual 0.75 times
    # the 40 rate = 30 USD; exactly the carried 1.5 shares are removed at posting, so
    # shares and cash are never both in equity (R7, SME1, Q-B).
    FIXED.weights = {}
    hist = _two_split_history(settlement=True)
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(date(2005, 2, 2), date(2005, 2, 10), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    assert result.final_state.cash == D(300)
    assert result.days[-1].equity == D(300)


def test_f2_two_residuals_get_different_claims_from_one_rate():
    # One instrument-level rate of 4 USD per new share: a 0.25 residual claims 1.00
    # and a 0.75 residual claims 3.00, not the same fixed amount (SME1, Q-B).
    FIXED.weights = {}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 8), cash_in_lieu_amount=D(4),
                  cash_in_lieu_announced_on=date(2005, 1, 10), cash_in_lieu_evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, splits={"AAA": (split,)})
    p = make_prereg()
    claims = []
    for qty in (D(1), D(3)):
        initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": qty},
                            prior_close_equity=qty * D(100), peak_equity=qty * D(100))
        result = run_backtest(hist, p, make_limits(), _whole(p),
                              RunSpec(date(2005, 2, 2), date(2005, 2, 8), SCHED, (1, 0), initial))
        claims.append(next(r.amount for r in result.final_state.receivables if r.kind == "cash_in_lieu"))
    assert claims == [D("1.00"), D("3.00")]


def test_f2_buy_between_split_and_posting_does_not_change_removed_quantity():
    # With a buy between the split and the posting, the removed quantity is still the
    # carried residual: the settled book differs from the unsettled book by exactly
    # 1.5 shares (0.75 frozen x the later 2-for-1), independent of the buy (Q-B).
    FIXED.weights = {"AAA": D("1.0")}
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    spec = RunSpec(date(2005, 2, 2), date(2005, 2, 10), SCHED, (1, 0), initial)
    settled = run_backtest(_two_split_history(True), p, make_limits(), _whole(p), spec)
    unsettled = run_backtest(_two_split_history(False), p, make_limits(), _whole(p), spec)
    assert unsettled.final_state.positions["AAA"] - settled.final_state.positions["AAA"] == D("1.5")


def test_f2_benchmark_matches_the_engine_settlement():
    # The SPY benchmark uses the same rate, basis and removal: after the two splits
    # and the posting it holds no residual shares and the 30 USD claim (SME1, Q-B).
    hist = _two_split_history(settlement=True)
    p = make_prereg(symbols=("SPY",))
    # rename the instrument to the benchmark symbol
    bars = {"SPY": hist.bars["AAA"]}
    splits = {"SPY": tuple(Split("SPY", s.ex_date, s.new, s.old, s.announced_on, s.evidence_kind,
                                 s.announced_at, s.cash_in_lieu, s.cash_in_lieu_pay_date,
                                 s.cash_in_lieu_amount, s.cash_in_lieu_announced_on,
                                 s.cash_in_lieu_evidence_kind, s.cash_in_lieu_announced_at)
                           for s in hist.splits["AAA"])}
    hist = History(calendar=CAL, start=hist.start, bars=bars, splits=splits)
    bench = run_benchmark(hist, p, _whole(p), start=date(2005, 2, 2), end=date(2005, 2, 10),
                          pair=(1, 0), initial_cash=D(270), initial_positions={"SPY": D(3)})
    assert bench.final_positions["SPY"] == D(0)
    assert bench.final_cash == D(300)


# --- F3 / R19: the scored period excludes the common warm-up ----------------------

def test_f3_synthetic_window_invests_from_the_first_month_start():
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


# --- F4 / R12: a missing event-day adjustment is an error -------------------------

def test_f4_missing_event_day_adjustment_is_flagged():
    # Removing only the dividend day's vendor adjusted close must not let checks 6/7
    # pass: the event comparison needs that bar and its prior valid close (R12).
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:4]
    bars = (regular_bar(days[0], D(100), D(100), D(100), D(100), D(1000), D(100)),
            regular_bar(days[1], D(100), D(100), D(100), D(100), D(1000), None),
            regular_bar(days[2], D(100), D(100), D(100), D(100), D(1000), D(100)),
            regular_bar(days[3], D(100), D(100), D(100), D(100), D(1000), D(100)))
    div = Dividend("AAA", days[1], D(1), pay_date=days[2], announced_on=days[0],
                   evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, dividends={"AAA": (div,)})
    report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                required_end=days[-1], required_symbols=("AAA",))
    assert any(i.check == 6 and i.day == days[1] for i in report.issues)


# --- F5 / R20: the full T1 look-ahead acceptance test -----------------------------

def test_f5_full_t1_weights_and_orders_ignore_the_execution_bar_and_later():
    # For each sampled decision, mutate every bar from its OWN next execution session
    # inclusive, turn that execution bar into a no-trade bar so submissions go
    # unfilled, and add an unknown action on that execution day. The weights and the
    # submitted quantities (filled and unfilled) must not change (R20, T1, D.4, S3).
    prereg = load_registration(PREREG_PATH)
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": list(prereg.symbols),
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    hist_start, end = date(2005, 1, 3), date(2007, 12, 31)
    start = date(2007, 1, 3)  # the common warm-up precedes the scored window (T14)
    base = build_synthetic_history(fixture, CAL, start=hist_start, end=end)
    strategy = get_strategy(prereg.raw["strategy"]["name"])
    params = prereg.variant_params(1)
    limits = make_limits(allowed_symbols=prereg.symbols, max_weight_per_symbol="1.0")
    sched = ((start, params),)
    decisions = [date(2006, 12, 29), date(2007, 1, 31), date(2007, 2, 28), date(2007, 3, 30)]
    exercised_unfilled = False

    def submitted(result):
        rows = [(t.day, t.symbol, t.side, t.qty) for t in result.trades]
        rows += [(date.fromisoformat(u["day"]), u["symbol"], u["side"], D(u["qty"]))
                 for u in result.unfilled_orders]
        return sorted(rows)

    for dec in decisions:
        exec_session = CAL.session_after(dec)
        mutated_bars = {}
        for sym, series in base.bars.items():
            rows = []
            for b in series:
                if b.day < exec_session:
                    rows.append(b)
                elif b.day == exec_session:
                    rows.append(Bar(b.day, "no_trade"))  # the submission goes unfilled
                else:
                    rows.append(regular_bar(b.day, D(999), D(999), D(999), D(999), D(9999)))
            mutated_bars[sym] = tuple(rows)
        # An unknown action on the execution day, and a second one after it. Neither
        # is known before the open of the execution session.
        later = CAL.session_after(exec_session)
        mut_divs = {s: base.dividends.get(s, ()) + (
            Dividend(s, exec_session, D(1), pay_date=later, announced_on=exec_session,
                     evidence_kind="date_only"),
            Dividend(s, later, D(1), pay_date=CAL.session_after(later), announced_on=None),)
            for s in prereg.symbols}
        mutated = History(calendar=CAL, start=hist_start, bars=mutated_bars, dividends=mut_divs,
                          splits=base.splits, terminations=base.terminations)
        w_base = dict(compute_weights(strategy, base.as_of(dec, prereg.symbols), exec_session, params))
        w_mut = dict(compute_weights(strategy, mutated.as_of(dec, prereg.symbols), exec_session, params))
        assert w_mut == w_base
        spec = RunSpec(start, exec_session, sched, (1, 0))
        r_base = run_backtest(base, prereg, limits, prereg.sizing, spec)
        r_mut = run_backtest(mutated, prereg, limits, prereg.sizing, spec)
        assert submitted(r_mut) == submitted(r_base)
        # Where the session submits orders, the no-trade execution bar leaves them
        # unfilled: the submission is unchanged, only its fill outcome differs.
        if any(r[0] == exec_session for r in submitted(r_base)):
            assert any(u["day"] == exec_session.isoformat() for u in r_mut.unfilled_orders)
            exercised_unfilled = True
    assert exercised_unfilled


# --- F6 / R16: the intermediate v1 event header reads -----------------------------

def test_f6_intermediate_event_header_reads(tmp_path):
    # A generation written with the 13-column intermediate header (e74a3ef) reads; the
    # missing settlement notice fields stay unknown (R16).
    from trada.data.cache import INTERMEDIATE_EVENT_COLUMNS
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    bars = {"SPY": tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)}
    spl = Split("SPY", days[1], D(2), D(1), announced_on=days[0], evidence_kind="date_time",
                cash_in_lieu=True, cash_in_lieu_pay_date=days[2], cash_in_lieu_amount=D("0.50"))
    base = tmp_path / "v1" / "eodhd"
    gen = base / "generations" / "g1"
    (gen / "bars").mkdir(parents=True)
    (gen / "events").mkdir(parents=True)
    files = []
    bar_rows = [bar_to_row(b) for b in bars["SPY"]]
    bar_raw = _csv_bytes(BAR_COLUMNS, bar_rows)
    (gen / "bars" / "SPY.csv").write_bytes(bar_raw)
    files.append({"symbol": "SPY", "kind": "bars", "first_date": days[0].isoformat(),
                  "last_date": days[-1].isoformat(), "row_count": len(bar_rows),
                  "sha256": __import__("trada.canonical", fromlist=["sha256_hex"]).sha256_hex(bar_raw),
                  "content_digest": bar_content_digest(bar_rows)})
    ev_rows = events_to_rows((), (spl,), ())
    ev_raw = _csv_bytes(INTERMEDIATE_EVENT_COLUMNS, ev_rows)
    (gen / "events" / "SPY.csv").write_bytes(ev_raw)
    files.append({"symbol": "SPY", "kind": "events", "first_date": days[1].isoformat(),
                  "last_date": days[1].isoformat(), "row_count": len(ev_rows),
                  "sha256": __import__("trada.canonical", fromlist=["sha256_hex"]).sha256_hex(ev_raw),
                  "content_digest": event_content_digest(ev_rows, INTERMEDIATE_EVENT_COLUMNS)})
    manifest = {"schema": "trada/price-cache/1", "source": "eodhd", "plan": "p",
                "terms_version": "1", "retrieval_time": "2005-01-01T00:00:00Z",
                "cutoff_session": days[-1].isoformat(), "calendar_name": "xnys",
                "calendar_version": 1, "calendar_sha256": "x", "generation_id": "g1",
                "files": files}
    manifest["generation_digest"] = generation_digest(manifest)
    (gen / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
    (base / "CURRENT").write_text("g1")
    reader = PinnedReader(tmp_path, "eodhd")
    _, rspl, _ = reader.events("SPY")
    assert rspl[0].cash_in_lieu is True
    assert rspl[0].cash_in_lieu_amount == D("0.50")
    assert rspl[0].cash_in_lieu_announced_on is None  # missing evidence stays unknown


# --- F7 / R10: the requested pair is validated before selection -------------------

def test_f7_unregistered_pair_rejected_even_with_no_winner():
    # A declining fixture has no winner, but the unregistered pair 99,9 must still be
    # rejected before selection runs (R10).
    prereg = load_registration(PREREG_PATH)
    symbols = list(prereg.symbols) + [prereg.risk_free_proxy]
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
               "base_price": "100", "drift_bps": "-5", "vol_bps": "10"}
    with pytest.raises(BacktestError):
        run_synthetic_all(prereg, make_limits(allowed_symbols=tuple(symbols)), prereg.sizing,
                          CAL, fixture, start=date(2007, 1, 3), end=date(2008, 6, 30), pair=(99, 9))


# --- F8 / SME9: the all-variant command emits one JSON object ---------------------

def test_f8_all_variants_json_is_one_object(tmp_path, capsys):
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


# --- F10 / SME2: a terminated holding is liquidated -------------------------------

def test_f10_termination_retires_the_position_and_triggers_the_loss():
    # 200 cash + 1 share at 100, proceeds rate 80: equity 280 at the termination close
    # and a 6.67% daily loss triggers the kill; the position is retired (SME2, Q-C).
    # The target holds the carried share so the warm-up-prefix decision does not sell it
    # before the termination (F-3 fixture).
    FIXED.weights = {"AAA": D("0.3333333333333333333333333333")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 4))
    term_day = date(2005, 2, 2)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days if d <= term_day)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   terminations={"AAA": Termination("AAA", term_day, D(80))})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 4), SCHED, (1, 0), initial))
    trigger = next(d for d in result.days if d.day == term_day)
    assert trigger.equity == D(280)
    assert result.first_kill is not None and result.first_kill.rule in ("A1", "daily_loss_limit")
    assert result.final_state.positions["AAA"] == D(0)
    assert result.final_state.cash == D(280)


def test_f10_termination_without_proceeds_stops():
    FIXED.weights = {}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 4))
    term_day = date(2005, 2, 2)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days if d <= term_day)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   terminations={"AAA": Termination("AAA", term_day, None)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, make_limits(), p.sizing,
                     RunSpec(date(2005, 2, 1), date(2005, 2, 4), SCHED, (1, 0), initial))


def test_f10_negative_liquidation_rate_rejected():
    with pytest.raises(EventError):
        Termination("AAA", date(2005, 2, 2), D(-1))


def test_f10_synthetic_builder_ends_bars_at_termination():
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "base_price": "100", "drift_bps": "2", "vol_bps": "50",
               "events": [{"symbol": "AAA", "kind": "termination", "date": "2005-01-10",
                           "proceeds": "80"}]}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 1, 20))
    assert hist.bars_of("AAA")[-1].day == date(2005, 1, 10)
    assert all(b.day <= date(2005, 1, 10) for b in hist.bars_of("AAA"))


# --- F11 / SME3: delayed buy fees reserve over dollar notionals -------------------

def test_f11_delayed_reservation_sums_to_principals_plus_exact_fee():
    # The fee is allocated over actual dollar notionals, so all reservations sum to
    # the reserved principals plus the exact rounded buy fee (SME3).
    p = make_prereg()
    limits = make_limits()
    marks = {"AAA": D(10), "BBB": D(100)}
    orders = (SimpleNamespace(symbol="AAA", side="buy", qty=D("4.5")),
              SimpleNamespace(symbol="BBB", side="buy", qty=D("0.25")))
    pending = _pending_with_fees(orders, marks, limits, D("0.001"), p.fees, D(1))
    total_fee = buy_fees([(o.qty, o.qty * marks[o.symbol]) for o in orders], p.fees, D(1))
    principals = sum((o.qty * marks[o.symbol] * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
                      for o in orders), D(0))
    assert sum((pi.reserved_cost for pi in pending), D(0)) == principals + total_fee
    # A single order reserves the whole fee, not a quantity-squared fraction.
    single = _pending_with_fees((orders[0],), marks, limits, D("0.001"), p.fees, D(1))
    base = D("4.5") * D(10) * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
    assert single[0].reserved_cost == base + buy_fees([(D("4.5"), D(45))], p.fees, D(1))


# --- F12 / SME5: blocked sales and the cash buffer --------------------------------

def test_f12_blocked_sales_make_the_cash_buffer_infeasible():
    # Three holdings of 100 USD exhaust a 300 USD book, each below the 35% cap; all
    # sales blocked. The final permitted book cannot restore the 6 USD buffer, so the
    # plan is infeasible and the trace holds the three C.3 values (SME5).
    p = make_prereg(symbols=("AAA", "BBB", "CCC"))
    limits = make_limits(max_weight_per_symbol="0.35", min_cash_buffer="0.02")
    marks = {"AAA": D(100), "BBB": D(100), "CCC": D(100)}
    account = SimpleNamespace(equity=D(300), cash=D(0))
    result = size_plan(session_date=date(2005, 2, 1),
                       target_weights={"AAA": D("0.3"), "BBB": D("0.3"), "CCC": D("0.3")},
                       marks=marks, stale=frozenset(),
                       blocked={"AAA": "none", "BBB": "none", "CCC": "none"},
                       account=account, positions={"AAA": D(1), "BBB": D(1), "CCC": D(1)},
                       pending=(), limits=limits, sizing=p.sizing, share_mode="fractional",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    assert result.infeasible and result.reason == "cash_buffer_unsellable_holding"
    reasons = {a.reason for a in result.adjustments}
    assert {"foregone_target_weight", "confirmed_cash", "marked_residual_holding"} <= reasons


# --- F13 / SME6: the delay keeps an exact closing sale ----------------------------

def test_f13_delay_keeps_the_exact_full_close():
    # A queued full-close of a 0.0000005-share residual survives the due-queue check
    # at the exact quantity, not rounded to zero (SME6, C.3 step 11).
    p = make_prereg()
    queued = (PendingIntent("AAA", "sell", D("0.0000005"), D(0)),)
    account = SimpleNamespace(equity=D(300), cash=D(300))
    result = cut_to_book(queued=queued, marks={"AAA": D(100)}, stale=frozenset(),
                         account=account, positions={"AAA": D("0.0000005")},
                         limits=make_limits(), sizing=p.sizing, fee_model=p.fees,
                         cost_per_side=D("0.001"), order_type="market", time_in_force="day")
    sells = [o for o in result.orders if o.side == "sell"]
    assert sells and sells[0].qty == D("0.0000005")


# --- F14 / SME7: the SHV proxy needs a verifiable opening mark --------------------

def test_f14_unpriced_shv_predecessor_gives_no_return():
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


# --- F15 / SME8: a confirmation binds to the market record ------------------------

def test_f15_confirmation_does_not_cross_clear_changed_prices():
    # Five equal closes at 100 and five at 80 give the same flag text but different
    # records; a confirmation for the 100 USD record must not clear the 80 USD flag
    # (SME8).
    def flag_at(price):
        days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 31))[:6]
        bars = tuple(regular_bar(d, price, price, price, price) for d in days)
        hist = History(calendar=CAL, start=days[0], bars={"AAA": bars})
        report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                    required_end=days[-1], required_symbols=("AAA",))
        issue = next(i for i in report.issues if i.is_flag and i.detail == "5 equal closes in a row")
        return report, issue

    report_a, issue_a = flag_at(D(100))
    report_b, issue_b = flag_at(D(80))
    assert issue_a.record_digest != issue_b.record_digest
    res = Resolution("confirm_reported_value", issue_a.record_digest, "issuer", "qa",
                     "sha256:rep", "irbux")
    assert any(i.record_digest == issue_b.record_digest for i in report_b.unresolved((res,)))