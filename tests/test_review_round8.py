"""Regression tests for PR #6 final small round on top of 64e9ed5.

Each test targets an item of the final re-review and SME re-check at 64e9ed5.
B1 refines ruling Q-B: the posting removes and pays only the held part of the
carried residual. Guards that also hold on 64e9ed5 are marked in the report.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from trada.backtest.benchmark import BenchmarkState, run_benchmark
from trada.backtest.engine import BacktestError, BookState, Entitlement, RunSpec, run_backtest
from trada.backtest.engine import _pending_with_fees
from trada.data.bars import History, regular_bar
from trada.data.events import Split
from trada.data.quality import Resolution, run_quality_checks
from trada.data.synthetic import build_synthetic_history
from trada.fees import buy_fees
from trada.prereg import Sizing, load_registration
from trada.research.selection import round_half_even_6dp
from trada.sizing import PendingIntent, size_plan
from tests.support.backtest import D, FIXED, calendar, make_limits, make_prereg

CAL = calendar()
SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)
REPO = Path(__file__).resolve().parent.parent
PREREG_PATH = REPO / "prereg" / "base-trend-001.toml"


def _whole(p):
    return Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)


def _sale_before_notice_history():
    """A 1-for-4 reverse split leaves a residual; the notice comes five sessions later."""
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 15))
    ex = date(2005, 2, 2)
    bars = []
    for d in days:
        price = D(10) if d < ex else D(40)
        bars.append(regular_bar(d, price, price, price, price))
    split = Split("AAA", ex, D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 10), cash_in_lieu_amount=D(40),
                  cash_in_lieu_announced_on=date(2005, 2, 7), cash_in_lieu_evidence_kind="date_only")
    return History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars)},
                   splits={"AAA": (split,)}), ex


# --- B1: a closing sale before the notice must not create a short position --------

def test_b1_full_sale_before_notice_whole_mode():
    # The zero target closes the whole 0.75-share position before the notice. At the
    # posting nothing is held, so there is no claim and the position stays 0 (B1).
    FIXED.weights = {}
    hist, ex = _sale_before_notice_history()
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300),
                        active_target={"AAA": D(0)})
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(ex, date(2005, 2, 15), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    assert result.final_state.cash == D(270) + D(30) - result.fees_paid - result.costs_paid
    assert not any(r.kind == "cash_in_lieu" for r in result.final_state.receivables)
    assert all(d.gross_exposure >= D(0) for d in result.days)


def test_b1_full_sale_before_notice_fractional_mode():
    # The same sequence in the registered fractional mode leaves a sub-step residual.
    # The full close sells it; the posting must not go short (B1).
    FIXED.weights = {}
    hist, ex = _sale_before_notice_history()
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(270), positions={"AAA": D("3.000003")},
                        prior_close_equity=D("300.00003"), peak_equity=D("300.00003"),
                        active_target={"AAA": D(0)})
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(ex, date(2005, 2, 15), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    assert all(d.gross_exposure >= D(0) for d in result.days)


def test_b1_partial_sale_before_notice_pays_only_the_held_part():
    # A carried residual of 3 shares with 2 shares still held pays two thirds of the
    # 30 USD claim, and removes only the 2 held shares (B1, Q-B).
    target = D("0.0666666666666666666666666667")
    FIXED.weights = {"AAA": target}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 15))
    bars = tuple(regular_bar(d, D(10), D(10), D(10), D(10)) for d in days)
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars})
    p = make_prereg()
    notice = date(2005, 2, 7)
    ent = Entitlement("AAA", D(30), date(2005, 2, 2), date(2005, 2, 10), notice,
                      kind="cash_in_lieu", residual_qty=D(3), frozen_residual=D("0.75"),
                      rate=D(40))
    initial = BookState(as_of=date(2005, 2, 3), cash=D(270), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300), deferred=(ent,),
                        active_target={"AAA": target})
    result = run_backtest(hist, p, make_limits(), _whole(p),
                          RunSpec(date(2005, 2, 4), notice, SCHED, (1, 0), initial))
    claims = [r.amount for r in result.final_state.receivables if r.kind == "cash_in_lieu"]
    assert result.final_state.positions["AAA"] == D(0)
    assert claims == [D(20)]
    assert all(d.gross_exposure >= D(0) for d in result.days)


def test_b1_benchmark_keeps_the_same_held_part_rule():
    # The benchmark posts no claim when nothing is held, and never goes short (B1).
    days = CAL.sessions_between(date(2005, 2, 4), date(2005, 2, 15))
    bars = tuple(regular_bar(d, D(10), D(10), D(10), D(10)) for d in days)
    hist = History(calendar=CAL, start=days[0], bars={"SPY": bars})
    p = make_prereg(symbols=("SPY",))
    notice = date(2005, 2, 7)
    state = BenchmarkState(cash=D(300), positions={"SPY": D(0)}, receivables=(),
                           deferred=((notice, D(30), date(2005, 2, 10), "cash_in_lieu",
                                      D("0.75"), D("0.75"), D(40)),), invested=True)
    bench = run_benchmark(hist, p, _whole(p), start=date(2005, 2, 4), end=date(2005, 2, 15),
                          pair=(1, 0), initial_state=state)
    assert bench.final_positions["SPY"] >= D(0)
    assert bench.final_cash == D(300)


# --- B2: T14 refuses a window that starts before the common warm-up ---------------

def test_b2_early_window_is_refused(tmp_path, capsys):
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


def test_b2_warm_window_trades_on_its_first_scored_day():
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


# --- S1: a numeric zero proceeds rate is known, not missing -----------------------

def test_s1_numeric_zero_proceeds_is_a_known_zero_rate():
    # JSON 0 is a known zero recovery: the holding retires and the loss check runs.
    # Only null or an absent value is unresolved consideration (S1, Q-C).
    # The target holds the carried share so the warm-up-prefix decision does not sell it
    # before the termination (F-3 fixture).
    FIXED.weights = {"AAA": D("0.3333333333333333333333333333")}
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "base_price": "100", "drift_bps": "0", "vol_bps": "0",
               "events": [{"symbol": "AAA", "kind": "termination", "date": "2005-02-02",
                           "proceeds": 0}]}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 2, 8))
    assert hist.terminations["AAA"].proceeds == D(0)
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0), initial))
    assert result.final_state.positions["AAA"] == D(0)
    trigger = next(d for d in result.days if d.day == date(2005, 2, 2))
    assert trigger.equity == D(200)
    assert result.first_kill is not None


def test_s1_null_proceeds_is_still_unresolved():
    # A null rate stays unresolved consideration and stops the run (S1 guard).
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "base_price": "100", "drift_bps": "0", "vol_bps": "0",
               "events": [{"symbol": "AAA", "kind": "termination", "date": "2005-02-02",
                           "proceeds": None}]}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 2, 8))
    assert hist.terminations["AAA"].proceeds is None
    p = make_prereg()
    initial = BookState(as_of=date(2005, 1, 31), cash=D(200), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    with pytest.raises(BacktestError):
        run_backtest(hist, p, make_limits(), p.sizing,
                     RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0), initial))


# --- S4: the sizing trace of a partly permitted sale ------------------------------

def test_s4_trace_records_the_final_holding_and_both_cash_values():
    # A 1.5-share holding at 100 USD permits a one-share sale. The marked residual is
    # the final 50 USD holding. Confirmed cash (150) and spendable cash (139.48) stay
    # separate (S4, A.3).
    p = make_prereg()
    account = SimpleNamespace(equity=D(300), cash=D(150))
    pending = (PendingIntent("BBB", "buy", D("0.1"), D("10.52")),)
    result = size_plan(session_date=date(2005, 2, 1), target_weights={"AAA": D(0)},
                       marks={"AAA": D(100)}, stale=frozenset(), blocked={"AAA": "whole"},
                       account=account, positions={"AAA": D("1.5")}, pending=pending,
                       limits=make_limits(), sizing=p.sizing, share_mode="whole",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    by_reason = {a.reason: a for a in result.adjustments}
    assert by_reason["marked_residual_holding"].before == D(50)
    assert by_reason["confirmed_cash"].before == D(150)
    assert by_reason["spendable_cash"].before == D("139.48")


# --- S5: a changed open invalidates an old confirmation ---------------------------

def test_s5_changed_open_invalidates_the_confirmation():
    # The flagged bar's close stays 100 USD but its open changes to 99 USD. The open
    # sets a simulated fill, so the record digest must change (S5, C.2).
    def flag(open_price):
        days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 31))[:6]
        bars = tuple(regular_bar(d, open_price if i == 4 else D(100), D(100),
                                 min(open_price, D(100)) if i == 4 else D(100), D(100))
                     for i, d in enumerate(days))
        hist = History(calendar=CAL, start=days[0], bars={"AAA": bars})
        report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                    required_end=days[-1], required_symbols=("AAA",))
        issue = next(i for i in report.issues if i.is_flag and i.detail == "5 equal closes in a row")
        return report, issue

    report_a, issue_a = flag(D(100))
    report_b, issue_b = flag(D(99))
    assert issue_a.record_digest != issue_b.record_digest
    res = Resolution("confirm_reported_value", issue_a.record_digest, "issuer", "qa",
                     "sha256:rep", "irbux")
    assert any(i.record_digest == issue_b.record_digest for i in report_b.unresolved((res,)))


# --- S6: the JSON gives the registered comparison score ---------------------------

def test_s6_json_gives_the_registered_comparison_score(tmp_path, capsys):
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


# --- N1: the fee remainder goes to the final buy ----------------------------------

def test_n1_three_buy_reservations_sum_exactly_to_the_registered_fee():
    # Three equal dollar notionals split the fee into repeating decimals. The final
    # buy takes the remainder, so the sum is exact (N1).
    p = make_prereg(symbols=("AAA", "BBB", "CCC"))
    limits = make_limits()
    marks = {"AAA": D(10), "BBB": D(10), "CCC": D(10)}
    orders = tuple(SimpleNamespace(symbol=s, side="buy", qty=D(1)) for s in ("AAA", "BBB", "CCC"))
    pending = _pending_with_fees(orders, marks, limits, D("0.001"), p.fees, D(1))
    total_fee = buy_fees([(o.qty, o.qty * marks[o.symbol]) for o in orders], p.fees, D(1))
    principals = sum((o.qty * marks[o.symbol] * (D(1) + limits.buy_reserve) * (D(1) + D("0.001"))
                      for o in orders), D(0))
    assert sum((pi.reserved_cost for pi in pending), D(0)) == principals + total_fee


# --- S2: the cache document states the units --------------------------------------

def test_s2_cache_document_states_the_rate_units():
    text = (REPO / "docs" / "price-cache.md").read_text()
    assert "USD for each NEW share on the\n  ex-date basis" in text
    assert "USD for each share on the termination-day share basis" in text
    assert "rounded half up to the cent" in text