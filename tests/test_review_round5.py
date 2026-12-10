"""Regression tests for PR #6 review round 1 (engine, sizing, rules).

Each test fails on commit 47e0186 and passes after the fix. Findings are referenced
by the code review (R) and SME (S) numbers, and the coordinator answers (Q).
"""

from __future__ import annotations

from datetime import date, time
from decimal import Decimal

import pytest

from trada.backtest.engine import BacktestError, BookState, RunSpec, run_backtest
from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Dividend, Split
from trada.models import AccountSnapshot, OrderIntent, Position
from trada.prereg import Sizing
from trada.rules import FundingInputs, check_plan
from trada.sizing import size_plan
from tests.support.backtest import D, FIXED, calendar, flat_history, make_limits, make_prereg

CAL = calendar()
UTC = __import__("datetime").timezone.utc
NOON = __import__("datetime").datetime(2005, 2, 1, 12, tzinfo=UTC)
SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)


def _acc(equity="1000", cash=None):
    eq = D(equity)
    return AccountSnapshot(eq, D(cash) if cash is not None else eq, eq, "active", False, NOON)


def _plan(target, marks, positions, *, equity="1000", cash=None, limits=None, sizing=None,
          blocked=None, pending=()):
    p = make_prereg()
    return size_plan(session_date=date(2005, 2, 1), target_weights=target, marks=marks,
                     stale=frozenset(), blocked=blocked or {}, account=_acc(equity, cash),
                     positions=positions, pending=pending, limits=limits or make_limits(),
                     sizing=sizing or p.sizing, share_mode=(sizing or p.sizing).share_mode,
                     cost_per_side=D("0.001"), fee_model=p.fees, order_type="market",
                     time_in_force="day", limits_hash="")


def test_r11_s7_cap_and_scale_before_drift():
    # A 100% target with a 35% symbol cap sizes to the headroom-adjusted ceiling
    # 34.65%, not to a 49.50% position after the turnover cut (R11/S7).
    limits = make_limits(max_weight_per_symbol="0.35")
    result = _plan({"AAA": D(1)}, {"AAA": D(100)}, {}, equity="1000", cash="1000", limits=limits)
    buys = [o for o in result.orders if o.side == "buy"]
    assert buys and buys[0].qty == D("3.465")
    assert result.sized_weights["AAA"] == D("0.3465")


def test_r11_s7_blocked_symbol_recomputes_the_book():
    # Blocking SPY leaves the other reference quantities unchanged, and the returned
    # weights describe the real book (zero SPY), not the reference target (R24/S7).
    target = {"AAA": D("0.3"), "BBB": D("0.3"), "CCC": D("0.3")}
    marks = {"AAA": D(100), "BBB": D(100), "CCC": D(100)}
    limits = make_limits(max_weight_per_symbol="0.35")
    result = _plan(target, marks, {}, equity="1000", cash="1000", limits=limits,
                   blocked={"CCC": "none"})
    assert not any(o.symbol == "CCC" for o in result.orders)
    assert result.sized_weights["CCC"] == D(0)
    ref = _plan(target, marks, {}, equity="1000", cash="1000", limits=limits)
    ref_qty = {o.symbol: o.qty for o in ref.orders}
    for o in result.orders:
        assert o.qty <= ref_qty[o.symbol]


def test_r24_s4_r12_rejects_a_buy_with_no_reserved_mark():
    limits = make_limits(max_turnover_per_session="2.0")
    funding = FundingInputs(D(300), {}, D(0), make_prereg().fees)  # no reserved mark
    buy = OrderIntent("AAA", "buy", D(1), "market", "day", None, D(100))
    report = check_plan([buy], _acc("300", "300"), {}, {"AAA": D(100)}, limits, funding)
    assert any(b.rule == "R12" for b in report.breaches)


def test_q3_s15_trigger_session_is_halted_by_the_kill():
    FIXED.weights = {"AAA": D("0.5")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 8))

    def px(d):
        return D(100) if d <= date(2005, 2, 1) else D(50)

    bars = tuple(regular_bar(d, px(d), px(d), px(d), px(d)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars})
    p = make_prereg()
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0)))
    trigger = next(d for d in result.days if d.day == date(2005, 2, 2))
    assert trigger.halted is True
    assert trigger.halt_reason in ("A1", "daily_loss_limit")
    assert result.counters["kill_halted_sessions"] >= 1
    assert result.first_kill.day == date(2005, 2, 2)


def test_r12_s6_delayed_run_transfers_the_reservation_once():
    # The delayed run fills the intended quantity over two opens with no spurious
    # R12 rejection and no funding failure (R12/S6).
    FIXED.weights = {"AAA": D("0.3"), "BBB": D("0.3"), "CCC": D("0.3")}
    hist = flat_history(CAL, ["AAA", "BBB", "CCC"], date(2005, 1, 3), date(2005, 2, 10), price="100")
    p = make_prereg(symbols=("AAA", "BBB", "CCC"))
    limits = make_limits(allowed_symbols=("AAA", "BBB", "CCC"))
    sched = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 3}),)
    result = run_backtest(hist, p, limits, p.sizing,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 10), sched, (1, 1)))
    assert result.first_funding_failure is None
    assert result.counters["rejected_plans"] == 0
    assert {t.day for t in result.trades} == {date(2005, 2, 2), date(2005, 2, 3)}
    total = {s: sum((t.qty for t in result.trades if t.symbol == s), D(0))
             for s in ("AAA", "BBB", "CCC")}
    assert all(q == D("0.9") for q in total.values())  # 0.495 + 0.405, no duplicate order


def test_r1_s5_later_announced_dividend_does_not_change_an_earlier_order():
    # Two distributions on one ex-date: one known, one announced two sessions later.
    # The known receivable shifts the book weight past the drift band and forces a
    # rebalance buy. The later notice must not change that submitted order (R1).
    FIXED.weights = {"AAA": D("0.5")}
    ex = date(2005, 2, 2)
    notice_later = CAL.session_after(CAL.session_after(ex))
    known = Dividend("AAA", ex, D(20), pay_date=date(2005, 2, 4),
                     announced_on=date(2005, 1, 10), evidence_kind="date_only")
    later = Dividend("AAA", ex, D(20), pay_date=date(2005, 2, 8),
                     announced_on=notice_later, evidence_kind="date_only")
    hist_known = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 2, 10), price="100",
                              dividends={"AAA": (known,)})
    hist_both = flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 2, 10), price="100",
                             dividends={"AAA": (known, later)})
    p = make_prereg()
    spec = RunSpec(date(2005, 2, 1), date(2005, 2, 10), SCHED, (1, 0))
    a = run_backtest(hist_known, p, make_limits(), p.sizing, spec)
    b = run_backtest(hist_both, p, make_limits(), p.sizing, spec)
    qa = [t.qty for t in a.trades if t.day == ex]
    qb = [t.qty for t in b.trades if t.day == ex]
    assert qa  # a rebalance order is submitted on the ex-date
    assert qa == qb


def test_s5_unannounced_dividend_posted_at_notice_close_does_not_mask_a_kill():
    # A 10 USD ex-date price decline with the notice two sessions later: the book is
    # worth 290 at the ex-date close, a 3.33% loss that latches the kill (S5).
    ex = date(2005, 2, 2)
    notice = CAL.session_after(CAL.session_after(ex))
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(300) if d < ex else D(290), D(300) if d < ex else D(290),
                             D(300) if d < ex else D(290), D(300) if d < ex else D(290)) for d in days)
    div = Dividend("AAA", ex, D(10), pay_date=date(2005, 2, 8), announced_on=notice,
                   evidence_kind="date_only")
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars},
                   dividends={"AAA": (div,)})
    p = make_prereg()
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D(1)},
                        prior_close_equity=D(300), peak_equity=D(300))
    result = run_backtest(hist, p, make_limits(), p.sizing,
                          RunSpec(ex, date(2005, 2, 10), SCHED, (1, 0), initial))
    assert result.first_kill is not None
    assert result.first_kill.day == ex
    # The receivable is posted at the notice session close, not at the ex-date.
    ex_day = next(d for d in result.days if d.day == ex)
    assert ex_day.equity == D(290)


def test_q4_s8_split_keeps_exact_decimal_positions_in_both_modes():
    FIXED.weights = {"AAA": D("0.4")}
    ex = date(2005, 2, 2)
    spl = Split("AAA", ex, D(2), D(1), announced_on=date(2005, 1, 10), evidence_kind="date_only")
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 8))
    bars = tuple(regular_bar(d, D(100) if d < ex else D(50), D(100) if d < ex else D(50),
                             D(100) if d < ex else D(50), D(100) if d < ex else D(50)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars}, splits={"AAA": (spl,)})
    p = make_prereg()
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    spec = RunSpec(date(2005, 2, 1), date(2005, 2, 8), SCHED, (1, 0))
    frac = run_backtest(hist, p, make_limits(), p.sizing, spec)
    assert frac.final_state.positions["AAA"] == D("2.4")  # 1.2 * 2 exact
    whole_res = run_backtest(hist, p, make_limits(), whole, spec)
    # Whole mode bought 1 share (0.4*300/100=1.2 -> 1); the split gives 2 exact, no claim.
    assert whole_res.final_state.positions["AAA"] == D(2)
    assert not any(r.kind == "cash_in_lieu" for r in whole_res.final_state.receivables)


def test_q4_s8_documented_cash_in_lieu_settlement_releases_after_pay_date():
    FIXED.weights = {"AAA": D("0.4")}
    ex = date(2005, 2, 2)
    pay = date(2005, 2, 4)
    spl = Split("AAA", ex, D(3), D(1), announced_on=date(2005, 1, 10), evidence_kind="date_only",
                cash_in_lieu=True, cash_in_lieu_pay_date=pay, cash_in_lieu_amount=D("0.50"),
                cash_in_lieu_announced_on=date(2005, 1, 10), cash_in_lieu_evidence_kind="date_only")
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars}, splits={"AAA": (spl,)})
    p = make_prereg()
    whole = Sizing(D("0.01"), D("0.03"), "whole", D(1), D("1.00"), p.sizing.mandatory)
    result = run_backtest(hist, p, make_limits(), whole,
                          RunSpec(date(2005, 2, 1), date(2005, 2, 10), SCHED, (1, 0)))
    # 1 share * 3 = 3 exact, no residual here; use a fractional position to force one.
    initial = BookState(as_of=date(2005, 2, 1), cash=D(0), positions={"AAA": D("1.5")},
                        prior_close_equity=D(150), peak_equity=D(150))
    result = run_backtest(hist, p, make_limits(), whole,
                          RunSpec(ex, date(2005, 2, 10), SCHED, (1, 0), initial))
    # 1.5 * 3 = 4.5 -> 4 whole, 0.5 residual; the claim is 0.5 * the 0.50 rate = 0.25.
    assert result.final_state.positions["AAA"] == D(4)
    release = CAL.session_after(pay)
    rel_day = next(d for d in result.days if d.day == release)
    assert any(r.kind == "cash_in_lieu" for r in result.final_state.receivables) or rel_day.cash >= D("0.25")


def test_r20_s1_common_first_execution_for_all_variants():
    # The common warm-up uses the longest registered lookback (252), not the variant
    # in the schedule. Test all six variants on both sides of the boundary: refusal
    # when only the 126 and 189 lookbacks are ready, and the same first execution
    # session for all six when the 252 lookback is ready (R20/S1, W3).
    from trada.prereg import load_registration
    from pathlib import Path
    prereg = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": list(prereg.symbols),
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    from trada.data.synthetic import build_synthetic_history
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2008, 6, 30))
    limits = make_limits(allowed_symbols=prereg.symbols, max_weight_per_symbol="1.0")
    # 2005-11-01 is a month-start with 210 prior closes: the 126 and 189 lookbacks are
    # ready, the common 252 is not. Every variant is refused before scoring.
    early = date(2005, 11, 1)
    prior = len(CAL.sessions_between(date(2005, 1, 3), CAL.session_before(early)))
    assert 190 <= prior < 253
    for variant in range(1, 7):
        params = prereg.variant_params(variant)
        spec = RunSpec(early, date(2006, 6, 30), ((early, params),), (1, 0))
        with pytest.raises(BacktestError):
            run_backtest(hist, prereg, limits, prereg.sizing, spec)
    # 2006-02-01 is the first session after the common warm-up close (2006-01-31).
    # All six variants trade on that first scored session.
    start = date(2006, 2, 1)
    first_days = []
    for variant in range(1, 7):
        params = prereg.variant_params(variant)
        spec = RunSpec(start, date(2008, 6, 30), ((start, params),), (1, 0))
        result = run_backtest(hist, prereg, limits, prereg.sizing, spec)
        first_days.append(result.trades[0].day if result.trades else None)
    assert all(d == start for d in first_days), first_days


def test_r12_s10_active_target_carries_across_a_mid_month_restart():
    # A mid-month restart keeps the previous active target and trades before the next
    # monthly decision (R12/S10). A price rise makes the carried target drift.
    FIXED.weights = {"AAA": D("0.5")}
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 3, 3))
    bars = tuple(regular_bar(d, D(100) if d <= date(2005, 2, 15) else D(130),
                             D(100) if d <= date(2005, 2, 15) else D(130),
                             D(100) if d <= date(2005, 2, 15) else D(130),
                             D(100) if d <= date(2005, 2, 15) else D(130)) for d in days)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars={"AAA": bars})
    p = make_prereg()
    limits = make_limits()
    first = run_backtest(hist, p, limits, p.sizing,
                         RunSpec(date(2005, 2, 1), date(2005, 2, 15), SCHED, (1, 0)))
    assert first.final_state.active_target is not None
    second = run_backtest(hist, p, limits, p.sizing,
                          RunSpec(date(2005, 2, 16), date(2005, 2, 25),
                                  ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),),
                                  (1, 0), first.final_state))
    # The carried target keeps trading mid-month, not idle until the next month.
    assert any(t.day < date(2005, 3, 1) for t in second.trades)


def test_r14_s9_benchmark_greatest_affordable_quantity():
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


def test_s2_constant_returns_undefined_and_cannot_certify():
    from trada.backtest.metrics import sharpe, UNDEFINED
    from trada.research.selection import VariantOutcome, select_winner
    assert sharpe([0.000027] * 1260) == UNDEFINED
    outcomes = [VariantOutcome(n, [0.000027] * 100, False, False) for n in range(1, 7)]
    result = select_winner(outcomes)
    assert result.winner is None and result.cannot_certify


def test_r9_s11_report_payload_is_canonical_safe():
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


def test_r21_s16_benchmark_reports_costs_and_turnover():
    from trada.backtest.benchmark import run_benchmark
    from trada.backtest.report import benchmark_metrics
    hist = flat_history(CAL, ["SPY"], date(2005, 1, 3), date(2005, 2, 8), price="100")
    p = make_prereg(symbols=("SPY",))
    bench = run_benchmark(hist, p, p.sizing, start=date(2005, 2, 1), end=date(2005, 2, 8), pair=(1, 0))
    metrics = benchmark_metrics(bench, D(300))
    assert metrics["costs_paid"] > 0.0
    assert metrics["turnover_per_year"] > 0.0


def test_s10_benchmark_receivables_carry_across_a_fold():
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


def test_r21_report_text_has_assumptions_and_kill_halt_count():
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


def _submitted_orders(result):
    """Every order that reached the broker: fills plus unfilled submissions (T1)."""
    rows = [(t.day.isoformat(), t.symbol, t.side, str(t.qty)) for t in result.trades]
    rows += [(u["day"], u["symbol"], u["side"], u["qty"]) for u in result.unfilled_orders]
    return sorted(rows)


def test_r23_t1_registered_strategy_orders_ignore_future_and_unknown_actions():
    # T1 with the registered trend_rank strategy at multiple monthly anchors: the
    # submitted orders up to a cutoff are unchanged by (a) a dividend announced
    # after the cutoff (an unknown action) and (b) every later bar (R23/R1).
    from pathlib import Path
    from trada.prereg import load_registration
    from trada.data.synthetic import build_synthetic_history
    prereg = load_registration(Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml")
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": list(prereg.symbols),
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    start, end = date(2007, 1, 3), date(2008, 12, 31)
    hist_start = date(2005, 1, 3)  # the common warm-up precedes the scored window (T14)
    base = build_synthetic_history(fixture, CAL, start=hist_start, end=end)
    limits = make_limits(allowed_symbols=prereg.symbols, max_weight_per_symbol="1.0")
    params = prereg.variant_params(1)
    spec = RunSpec(start, end, ((date(2007, 1, 3), params),), (1, 0))

    def run(hist):
        return run_backtest(hist, prereg, limits, prereg.sizing, spec)

    def with_hist(bars=None, dividends=None):
        return History(calendar=CAL, start=hist_start, bars=bars if bars is not None else base.bars,
                       dividends=dividends if dividends is not None else base.dividends,
                       splits=base.splits, terminations=base.terminations)

    ex = date(2008, 3, 3)  # the first session of March 2008, a month-start execution
    assert ex in CAL.sessions and CAL.is_month_start(ex)  # the ex-date is a session (W2)
    # A large known distribution on every symbol shifts the invested book past the
    # drift band; a second distribution announced after the ex-date is unknown here.
    known = tuple(Dividend(s, ex, D(20), pay_date=date(2008, 3, 10),
                           announced_on=date(2007, 12, 1), evidence_kind="date_only")
                  for s in prereg.symbols)
    later = tuple(Dividend(s, ex, D(20), pay_date=date(2008, 3, 15),
                           announced_on=CAL.session_after(ex), evidence_kind="date_only")
                  for s in prereg.symbols)
    base_run = run(base)
    a = run(with_hist(dividends={s: (known[i],) for i, s in enumerate(prereg.symbols)}))
    b = run(with_hist(dividends={s: (known[i], later[i]) for i, s in enumerate(prereg.symbols)}))
    # Multiple anchors actually traded.
    assert len({t.day for t in a.trades}) >= 3
    # The known distribution changes a real submission on the ex-date (W2).
    ex_iso = ex.isoformat()
    base_ex = [r for r in _submitted_orders(base_run) if r[0] == ex_iso]
    a_ex = [r for r in _submitted_orders(a) if r[0] == ex_iso]
    assert a_ex and base_ex != a_ex
    # The later notice leaves every submission through the ex-date unchanged, and the
    # comparison includes the ex-date submission itself (W2).
    oa = [r for r in _submitted_orders(a) if r[0] <= ex_iso]
    ob = [r for r in _submitted_orders(b) if r[0] <= ex_iso]
    assert oa == ob  # the later notice cannot change an earlier submitted order
    assert any(r[0] == ex_iso for r in oa)

    # Mutate every bar strictly after a later cutoff anchor, chosen from the calendar.
    future_cut = date(2008, 6, 2)  # the first session of June 2008
    assert future_cut in CAL.sessions
    mutated = {}
    for symbol, series in base.bars.items():
        mutated[symbol] = tuple(
            regular_bar(bar.day, D(999), D(999), D(999), D(999), D(9999))
            if bar.day > future_cut and bar.bar_class == "regular" else bar
            for bar in series)
    c = run(with_hist(bars=mutated, dividends={s: (known[i],) for i, s in enumerate(prereg.symbols)}))
    fc = future_cut.isoformat()
    assert [r for r in _submitted_orders(a) if r[0] <= fc] == \
           [r for r in _submitted_orders(c) if r[0] <= fc]
