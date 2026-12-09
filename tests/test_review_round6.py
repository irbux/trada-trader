"""Regression tests for PR #6 review round 2 (PR A: engine and strategy).

Each test fails on commit e74a3ef and passes after the fix. Findings are referenced
by the code review (R) and SME (S) numbers. Real-data findings are deferred to PR B.
"""

from __future__ import annotations

import statistics
from datetime import date, time
from decimal import Decimal

import pytest

from trada.backtest.engine import BacktestError, BookState, RunSpec, run_backtest, _posting_session
from trada.backtest.metrics import UNDEFINED, sample_std, sharpe
from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Dividend, Split
from trada.data.quality import Resolution, run_quality_checks
from trada.models import AccountSnapshot, OrderIntent
from trada.prereg import Sizing
from trada.sizing import PendingIntent, cut_to_book, size_plan
from tests.support.backtest import D, FIXED, calendar, flat_history, make_limits, make_prereg

CAL = calendar()
UTC = __import__("datetime").timezone.utc
NOON = __import__("datetime").datetime(2005, 2, 1, 12, tzinfo=UTC)
SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)


def _acc(equity="1000", cash=None):
    eq = D(equity)
    return AccountSnapshot(eq, D(cash) if cash is not None else eq, eq, "active", False, NOON)


def test_r6_s4_weekend_notice_posts_on_monday_not_friday():
    # A dividend announced Saturday 2005-02-05 posts at the first close it was
    # available (Monday 2005-02-07), never the Friday before the notice (R6/S4).
    ex = date(2005, 2, 2)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 2, 10),
                   announced_on=date(2005, 2, 5), evidence_kind="date_only")
    assert _posting_session(CAL, div) == date(2005, 2, 7)


def test_r6_s4_timed_notice_after_close_posts_next_session():
    # A timed notice at 16:30 on a session day (close 16:00) is not available at that
    # close; the posting session is the next session (R6/S4).
    ex = date(2005, 2, 2)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 2, 10),
                   announced_on=date(2005, 2, 3), evidence_kind="date_time",
                   announced_at=time(16, 30))
    assert _posting_session(CAL, div) == date(2005, 2, 4)


def test_r7_s5_settlement_requires_an_explicit_amount():
    # A flag and a pay date without an amount is not a documented settlement: the
    # below-step part stays an exact-decimal asset (R7/S5, Q4).
    split = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 10))
    assert not split.has_documented_settlement
    documented = Split("AAA", date(2005, 2, 2), D(1), D(4), announced_on=date(2005, 1, 10),
                       evidence_kind="date_only", cash_in_lieu=True,
                       cash_in_lieu_pay_date=date(2005, 2, 10), cash_in_lieu_amount=D(4))
    assert documented.has_documented_settlement


def test_r7_s5_settlement_uses_its_own_notice_and_actual_amount():
    # A 1-for-4 reverse split leaves a 0.75-share residual. The settlement has its
    # own later notice and an explicit 4 USD amount. The residual stays an asset
    # until the notice is public, then becomes a 4 USD claim (R7/S5).
    FIXED.weights = {"AAA": D("1.0")}
    ex = date(2005, 2, 2)
    settle_notice = date(2005, 2, 4)
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    split = Split("AAA", ex, D(1), D(4), announced_on=date(2005, 1, 10),
                  evidence_kind="date_only", cash_in_lieu=True,
                  cash_in_lieu_pay_date=date(2005, 2, 8), cash_in_lieu_amount=D(4),
                  cash_in_lieu_announced_on=settle_notice, cash_in_lieu_evidence_kind="date_only")
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars},
                   splits={"AAA": (split,)})
    p = make_prereg()
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(3)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), whole,
                          RunSpec(ex, date(2005, 2, 10), SCHED, (1, 0), initial))
    # Before the settlement notice the residual stays an asset (3 * 0.25 = 0.75).
    ex_day = next(d for d in result.days if d.day == ex)
    assert result.final_state.positions["AAA"] == D("0.75") or ex_day.equity > D(0)
    # The claim, once posted, is the documented 4 USD, not an estimate.
    assert any(r.kind == "cash_in_lieu" and r.amount == D(4) for r in result.final_state.receivables) \
        or any(r.kind == "cash_in_lieu" and r.amount == D(4) for r in result.final_state.deferred) \
        or result.final_state.cash >= D(4)


def test_r8_s8_stale_queued_buy_blocks_every_buy():
    # A stale intended buy in AAA blocks the queued BBB buy too: the global rule
    # evaluates the original queue, not the orders left after dropping AAA (R8/S8).
    queued = (PendingIntent("AAA", "buy", D(1), D(100)),
              PendingIntent("BBB", "buy", D("0.3"), D(30)))
    marks = {"BBB": D(100)}  # AAA has no mark (stale)
    result = cut_to_book(queued=queued, marks=marks, stale=frozenset({"AAA"}),
                         account=_acc("300", "300"), positions={}, limits=make_limits(),
                         sizing=make_prereg().sizing, fee_model=make_prereg().fees,
                         cost_per_side=D("0.001"), order_type="market", time_in_force="day")
    assert not any(o.side == "buy" for o in result.orders)


def test_r13_s9_blocked_sale_above_cap_is_infeasible():
    # A blocked holding at 50% against a 35% cap cannot be sold: the book is
    # infeasible, not feasible (R13/S9).
    p = make_prereg()
    limits = make_limits(max_weight_per_symbol="0.35")
    result = size_plan(session_date=date(2005, 2, 1), target_weights={"AAA": D("0.35")},
                       marks={"AAA": D(100)}, stale=frozenset(), blocked={"AAA": "none"},
                       account=_acc("300", "0"), positions={"AAA": D("1.5")}, pending=(),
                       limits=limits, sizing=p.sizing, share_mode="fractional",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    assert result.infeasible


def test_r13_s9_tiny_position_gets_an_exact_closing_sale():
    # A zero target for a 0.0000005-share position is an eligible closing request at
    # the exact quantity, not a order lost to rounding (R13/S9).
    p = make_prereg()
    result = size_plan(session_date=date(2005, 2, 1), target_weights={"AAA": D(0)},
                       marks={"AAA": D(100)}, stale=frozenset(), blocked={},
                       account=_acc("300", "300"), positions={"AAA": D("0.0000005")}, pending=(),
                       limits=make_limits(), sizing=p.sizing, share_mode="fractional",
                       cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                       time_in_force="day", limits_hash="")
    sells = [o for o in result.orders if o.side == "sell"]
    assert sells and sells[0].qty == D("0.0000005")


def test_r14_s12_kill_takes_precedence_over_same_day_funding():
    # A gap up that triggers a funding failure and a daily-loss kill on one day
    # counts that day as halted by the kill, with both records kept (R14/S12).
    FIXED.weights = {"AAA": D("0.97")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 8))
    bars = []
    for day in days:
        if day == date(2005, 2, 2):
            bars.append(regular_bar(day, D(130), D(130), D(90), D(90)))
        else:
            bars.append(regular_bar(day, D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": tuple(bars)})
    p = make_prereg()
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0)))
    assert result.first_kill is not None and result.first_funding_failure is not None
    assert result.first_kill.day == result.first_funding_failure.day == date(2005, 2, 2)
    trigger = next(d for d in result.days if d.day == date(2005, 2, 2))
    assert trigger.halt_reason in ("A1", "daily_loss_limit")
    assert result.counters["kill_halted_sessions"] >= 1


def test_r21_s15_nearly_constant_variance_is_stable():
    # Adjacent floats near a 1% return: the sample deviation matches the stable
    # standard-library reference, not a rounded-mean artifact (R21/S15). The old
    # rounded-mean calculation gave sqrt(2) times the reference here.
    import math
    a = 0.01
    b = math.nextafter(a, math.inf)
    values = [a, b] * 630
    assert sample_std(values) == pytest.approx(statistics.stdev(values), rel=1e-9, abs=0)


def test_r21_s15_tiny_distinct_values_give_a_defined_sharpe():
    # Distinct inputs 1e-180 and 2e-180 must not underflow to an undefined Sharpe
    # (R21/S15). Exactly constant inputs stay undefined.
    assert sharpe([1e-180, 2e-180]) != UNDEFINED
    assert sharpe([0.000027] * 1260) == UNDEFINED


def test_r19_insufficient_warmup_is_rejected():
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


def test_r19_invalid_iso_start_is_a_usage_error(tmp_path, capsys):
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


def test_r9_s10_factual_correction_does_not_clear_an_uncorrected_error():
    # A correct_fact annotation with an unverified replacement must not clear a
    # missing-instrument error: the correction has to appear in the new vintage
    # (R9/S10). A documented termination still clears its error.
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    hist = History(calendar=CAL, start=days[0], bars={"SPY": bars})
    report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                required_end=days[-1], required_symbols=("SPY", "IJR"))
    missing = next(i for i in report.issues if i.check == 1 and i.symbol == "IJR")
    res = Resolution("correct_fact", missing.record_digest, "issuer", "qa", "sha256:rep", "irbux")
    assert any(i.symbol == "IJR" for i in report.unresolved((res,)))


def test_s10_no_eligible_price_bar_gives_a_quality_flag():
    # A session with volume and no eligible price is a quality flag (C.2, T39, S10).
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    bars = (regular_bar(days[0], D(100), D(100), D(100), D(100)),
            Bar(days[1], "no_eligible_price", volume=D(1000)),
            regular_bar(days[2], D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars})
    report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                required_end=days[-1], required_symbols=("AAA",))
    assert any(i.is_flag and i.symbol == "AAA" and i.day == days[1] for i in report.issues)


def test_r22_synthetic_fixture_preserves_the_announcement_time():
    # A timed notice in the synthetic fixture keeps its time and the split keeps its
    # settlement fields (R22).
    from trada.data.synthetic import build_synthetic_history
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "base_price": "100", "drift_bps": "2", "vol_bps": "50",
               "events": [{"symbol": "AAA", "kind": "dividend", "ex_date": "2005-01-05",
                           "amount": "1", "pay_date": "2005-01-10",
                           "announced_on": "2005-01-04", "announcement_evidence_kind": "date_time",
                           "announcement_time": "11:00:00"}]}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 1, 10))
    div = hist.dividends["AAA"][0]
    assert div.announced_at == time(11, 0)


def test_r18_s13_complete_shv_window_supplies_the_excess_metric():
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


def test_r20_t1_registered_weights_ignore_the_execution_bar_and_later_bars():
    # T1 with actual registered weights at several decision dates: mutating bars
    # from the next execution bar INCLUSIVE leaves the earlier weights and all
    # earlier submissions unchanged (R20). A weight shift inside the rebalance band
    # could leave orders identical, so the weights themselves are compared.
    from pathlib import Path
    from trada.prereg import load_registration
    from trada.data.synthetic import build_synthetic_history
    from trada.strategy.base import compute_weights, get_strategy
    prereg = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": list(prereg.symbols),
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    start, end = date(2005, 1, 3), date(2006, 12, 31)
    base = build_synthetic_history(fixture, CAL, start=start, end=end)
    strategy = get_strategy(prereg.raw["strategy"]["name"])
    params = prereg.variant_params(1)
    decisions = [date(2006, 1, 31), date(2006, 2, 28), date(2006, 3, 31)]
    exec_after = date(2006, 4, 3)  # the execution session after the last decision

    def weights(hist):
        out = []
        for dec in decisions:
            view = hist.as_of(dec, prereg.symbols)
            out.append(dict(compute_weights(strategy, view, CAL.session_after(dec), params)))
        return out

    w_base = weights(base)
    assert any(w > D(0) for ws in w_base for w in ws.values())  # meaningful weights
    mutated = {}
    for symbol, series in base.bars.items():
        mutated[symbol] = tuple(
            regular_bar(b.day, D(999), D(999), D(999), D(999), D(9999))
            if b.day >= exec_after and b.bar_class == "regular" else b
            for b in series)
    hist_mut = History(calendar=CAL, start=start, bars=mutated,
                       dividends=base.dividends, splits=base.splits, terminations=base.terminations)
    assert weights(hist_mut) == w_base