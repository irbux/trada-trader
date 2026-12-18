"""No look-ahead: weights and orders ignore the execution bar, later bars and unknown events."""

import json
from datetime import date
from decimal import Decimal as D

from trada.backtest.engine import run_backtest, RunSpec
from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Dividend
from trada.data.synthetic import build_synthetic_history
from trada.prereg import load_registration
from trada.strategy.base import compute_weights, get_strategy
from trada_fetch.source import EodhdSource, FakeOpener

from tests.support.backtest import calendar, FIXED, flat_history, make_limits, make_prereg
from tests.support.fetch_env import _accepted, _guarded, END, REPO, START


CAL = calendar()


def _div_delivery(p, amount, notice, ex=date(2006, 2, 28)):
    # A sawtooth price path rebalances often, so the signal is marginal near the ex-date
    # and an undisclosed amount can change an order (the SME probe 1 path).
    from trada.data.quality import SHV_INCEPTION
    symbols = list(p.symbols) + [p.risk_free_proxy]
    replies = {}
    base = "https://eodhd.com/api"
    for offset, symbol in enumerate(symbols):
        sym_start = SHV_INCEPTION if symbol == p.risk_free_proxy else START
        # SHV's first trading session is 2007-01-11 (item 16); the vendor delivers no bar
        # before it, though the fetch requests from the inception 2007-01-05.
        delivery_start = date(2007, 1, 11) if symbol == p.risk_free_proxy else START
        days = CAL.sessions_between(delivery_start, END)
        rows = []
        for t, day in enumerate(days):
            price = D(100) + D(t % 7) * D("0.5") + D(offset) * D("0.01")
            rows.append({"date": day.isoformat(), "open": str(price), "high": str(price + 1),
                         "low": str(price - 1), "close": str(price), "volume": "1000",
                         "adjusted_close": str(price)})
        replies[f"{base}/eod/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = \
            json.dumps(rows).encode()
        div = []
        if symbol == "SPY":
            div = [{"declarationDate": notice.isoformat(), "recordDate": "2006-03-02",
                    "paymentDate": "2006-03-15", "currency": "USD",
                    "unadjustedValue": str(amount), "date": ex.isoformat()}]
        replies[f"{base}/div/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = \
            json.dumps(div).encode()
        replies[f"{base}/splits/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = b"[]"
    return EodhdSource(FakeOpener(replies))


def test_late_notice_does_not_change_an_earlier_order(tmp_path, monkeypatch, capsys):
    # Same OHLCV; the SPY ex-date is 2006-02-28, the notice 2006-03-08. Orders decided
    # before the notice must be equal for amount 0 and 0.08 (the terms are not yet known).
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    notice, ex = date(2006, 3, 8), date(2006, 2, 28)
    sigs = []
    for tag, amount in [("zero", D(0)), ("late", D("0.08"))]:
        repo, research, p, head = _accepted(tmp_path / tag, monkeypatch,
                                            _div_delivery(p, amount, notice, ex))
        code, o, e, books = _guarded(repo, monkeypatch, capsys)
        assert code == 0, (code, o, e)
        before = [(t.day.isoformat(), t.symbol, t.side, str(t.qty))
                  for b in books for t in b.trades if t.day < notice]
        before += [(r["day"], r["symbol"], r["side"], str(r["qty"]))
                   for b in books for r in b.unfilled_orders
                   if date.fromisoformat(r["day"]) < notice]
        sigs.append(sorted(before))
    assert sigs[0] == sigs[1]


SCHED = ((date(2005, 2, 1), {"lookback_sessions": 1, "top_k": 1}),)


def test_later_announced_dividend_does_not_change_an_earlier_order():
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


def _submitted_orders(result):
    """Every order that reached the broker: fills plus unfilled submissions (T1)."""
    rows = [(t.day.isoformat(), t.symbol, t.side, str(t.qty)) for t in result.trades]
    rows += [(u["day"], u["symbol"], u["side"], u["qty"]) for u in result.unfilled_orders]
    return sorted(rows)


def test_registered_strategy_orders_ignore_future_and_unknown_actions():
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


def test_registered_weights_ignore_the_execution_bar_and_later_bars():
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


PREREG_PATH = __import__("pathlib").Path(__file__).resolve().parent.parent / "prereg" / "base-trend-001.toml"


def test_full_t1_weights_and_orders_ignore_the_execution_bar_and_later():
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
