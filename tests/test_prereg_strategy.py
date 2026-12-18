"""Step 2 tests: strict prereg loaders (T61), fold-date check (T24), strategy (T14)."""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import trada.data
from trada.data.bars import History, HistoryView, regular_bar
from trada.data.calendar import load_calendar
from trada.prereg import (
    check_calendar,
    check_fold_dates,
    check_limits_and_sizing,
    evidence_sha256,
    load_approval,
    load_registration,
    load_resolutions,
    load_vintages,
    PreregError,
)
from trada.strategy.base import compute_weights, get_strategy, StrategyError, WarmupError
from trada.strategy.trend_rank import TrendRank

from tests.support.backtest import calendar, make_limits


REPO = Path(__file__).resolve().parent.parent


PREREG = REPO / "prereg"


CAL_PATH = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"


D = Decimal


@pytest.fixture(scope="module")
def prereg():
    return load_registration(PREREG / "base-trend-001.toml")


@pytest.fixture(scope="module", name="calendar")
def calendar_fixture():
    return load_calendar(CAL_PATH)


def test_registration_loads_and_hashes(prereg):
    assert prereg.id == "base-trend-001"
    assert prereg.sha256 == "eeb7792c4fe70fad30edfe644f871fc71299b4a21bb88d317b72c1788b3a74f1"
    assert prereg.symbols == ("SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD")
    assert prereg.grid_order == ((252, 4), (252, 3), (189, 4), (189, 3), (126, 4), (126, 3))
    assert prereg.trials == 6 and prereg.cumulative_trials == 6
    assert prereg.sizing.share_mode == "fractional"
    assert prereg.initial_equity_usd == D(300)


def test_t24_fold_dates_and_calendar(prereg, calendar):
    check_calendar(prereg, calendar)
    check_fold_dates(prereg, calendar)


def test_t24_refuses_a_different_date(prereg, calendar, tmp_path):
    text = (PREREG / "base-trend-001.toml").read_text()
    bad = text.replace('"2006-02-01", "2007-02-02"', '"2006-02-01", "2007-02-05"', 1)
    path = tmp_path / "bad.toml"
    path.write_text(bad)
    p = load_registration(path)
    with pytest.raises(PreregError):
        check_fold_dates(p, calendar)


def test_t61_unknown_key(prereg, tmp_path):
    text = (PREREG / "base-trend-001.toml").read_text()
    path = tmp_path / "bad.toml"
    path.write_text(text + '\nextra_key = "x"\n')
    with pytest.raises(PreregError, match="unknown key"):
        load_registration(path)


def test_t61_missing_key(tmp_path):
    text = (PREREG / "base-trend-001.toml").read_text()
    path = tmp_path / "bad.toml"
    path.write_text(text.replace('id = "base-trend-001"\n', "", 1))
    with pytest.raises(PreregError, match="missing key"):
        load_registration(path)


def test_t61_wrong_type(tmp_path):
    text = (PREREG / "base-trend-001.toml").read_text()
    path = tmp_path / "bad.toml"
    path.write_text(text.replace("trials = 6", 'trials = "six"', 1))
    with pytest.raises(PreregError, match="integer"):
        load_registration(path)


def test_t61_share_mode_list_refused(tmp_path):
    text = (PREREG / "base-trend-001.toml").read_text()
    path = tmp_path / "bad.toml"
    path.write_text(text.replace('share_mode = "fractional"', 'share_mode = ["fractional", "whole"]', 1))
    with pytest.raises(PreregError):
        load_registration(path)


def test_approval_loads():
    approval = load_approval(PREREG / "base-trend-001.approval.toml")
    assert approval.proposal_commit == "b2c967335509eee835a58d826adf9124d9a61277"
    assert approval.registration_sha256 == "eeb7792c4fe70fad30edfe644f871fc71299b4a21bb88d317b72c1788b3a74f1"
    assert approval.evidence_sha256 == "172d2d9200f94c76fd46b193991664f1c99f9d11d73d08d2629772210c60857e"
    assert approval.approved_by == "irbux"


def test_t61_approval_unknown_key(tmp_path):
    text = (PREREG / "base-trend-001.approval.toml").read_text()
    path = tmp_path / "bad.toml"
    path.write_text(text + '\nextra = "x"\n')
    with pytest.raises(PreregError, match="unknown key"):
        load_approval(path)


def test_resolutions_loads_empty():
    res = load_resolutions(PREREG / "base-trend-001.resolutions.toml")
    assert res.entries == ()
    assert res.sha256 == "b5d5324b9280173599072114f3c934762347f82836ea95770202f82855ee92ea"
    assert res.initial_bytes == (PREREG / "base-trend-001.resolutions.toml").read_bytes()


def test_evidence_hash():
    assert evidence_sha256(PREREG / "base-trend-001.evidence.md") == \
        "172d2d9200f94c76fd46b193991664f1c99f9d11d73d08d2629772210c60857e"


def _view(returns, anchor=date(2006, 1, 31), n=300):
    days = tuple(anchor - __import__("datetime").timedelta(days=i) for i in range(n - 1, -1, -1))
    symbols = tuple(sorted(returns))
    return HistoryView(decision_session=days[-1], symbols=symbols, axis=days,
                       dates_by_symbol={s: days for s in symbols},
                       closes={s: tuple(D(100) for _ in days) for s in symbols},
                       returns={s: tuple(returns[s]) for s in symbols},
                       anchor=anchor, terminated=frozenset())


def test_trend_rank_weights_and_floor():
    strat = TrendRank()
    n = 300
    # Three rising symbols, one flat, one falling.
    returns = {
        "SPY": [D(100) + D(i) for i in range(n)],
        "IJR": [D(100) + D(2) * i for i in range(n)],
        "EFA": [D(100) + D(3) * i for i in range(n)],
        "GLD": [D(100) for _ in range(n)],
        "TLT": [D(100) - D(i) for i in range(n)],
    }
    view = _view(returns)
    weights = compute_weights(strat, view, date(2006, 2, 1), {"lookback_sessions": 252, "top_k": 3})
    assert weights["EFA"] == D("0.333333")
    assert weights["IJR"] == D("0.333333")
    assert weights["SPY"] == D("0.333333")
    assert weights["GLD"] == D(0) and weights["TLT"] == D(0)
    assert sum(weights.values()) <= D(1)


def test_trend_rank_tie_break_alphabetical():
    strat = TrendRank()
    n = 300
    returns = {"BBB": [D(100) + D(i) for i in range(n)],
               "AAA": [D(100) + D(i) for i in range(n)]}
    view = _view(returns)
    weights = compute_weights(strat, view, date(2006, 2, 1), {"lookback_sessions": 252, "top_k": 1})
    assert weights["AAA"] == D(1) and weights["BBB"] == D(0)


def test_t14_warmup_refused():
    strat = TrendRank()
    returns = {"SPY": [D(100) + D(i) for i in range(50)]}
    view = _view(returns, n=50)
    with pytest.raises(WarmupError):
        compute_weights(strat, view, date(2006, 2, 1), {"lookback_sessions": 252, "top_k": 3})
    assert strat.warmup_sessions({"lookback_sessions": 252}) == 252


def test_compute_weights_rejects_bad_weights():
    class Bad:
        name = "bad"
        version = 1
        def warmup_sessions(self, params): return 0
        def target_weights(self, view, for_session, params):
            return {"SPY": D("1.5")}
    view = _view({"SPY": [D(100)] * 300})
    with pytest.raises(StrategyError):
        compute_weights(Bad(), view, date(2006, 2, 1), {})


def test_registry():
    assert get_strategy("trend_rank").name == "trend_rank"
    with pytest.raises(StrategyError):
        get_strategy("nope")


def test_t75_trial_count_invariant(tmp_path):
    text = (PREREG / "base-trend-001.toml").read_text()
    # A successor with 6 prior trials and 6 variants needs cumulative_trials = 12.
    bad = text.replace("prior_trials = 0", "prior_trials = 6", 1)
    path = tmp_path / "bad.toml"
    path.write_text(bad)  # cumulative_trials stays 6 -> refused
    with pytest.raises(PreregError, match="cumulative_trials"):
        load_registration(path)
    good = bad.replace("cumulative_trials = 6", "cumulative_trials = 12", 1)
    path2 = tmp_path / "good.toml"
    path2.write_text(good)
    p = load_registration(path2)
    assert p.cumulative_trials == 12


PREREG_FILE = REPO / "prereg" / "base-trend-001.toml"


def test_decimal_field_rejects_an_integer(tmp_path):
    text = PREREG_FILE.read_text()
    bad = text.replace('initial_equity_usd = "300"', "initial_equity_usd = 300", 1)
    path = tmp_path / "bad.toml"
    path.write_text(bad)
    with pytest.raises(PreregError, match="decimal string"):
        load_registration(path)


def test_limits_compare_buy_reserve_and_price_deviation():
    prereg = load_registration(PREREG_FILE)
    from trada.config import SizingConfig
    sizing = SizingConfig(prereg.sizing.headroom, prereg.sizing.rebalance_band,
                          prereg.sizing.min_order_notional_usd, prereg.sizing.share_mode,
                          prereg.sizing.quantity_step)
    # A stricter 6% buy reserve against the registered 5% is refused (S4).
    base = dict(allowed_symbols=prereg.symbols, max_weight_per_symbol="0.35")
    stricter = make_limits(**base, buy_reserve="0.06")
    with pytest.raises(PreregError, match="buy_reserve"):
        check_limits_and_sizing(prereg, stricter, sizing, prereg.symbols)
    deviant = make_limits(**base, max_price_deviation="0.02")
    with pytest.raises(PreregError, match="max_price_deviation"):
        check_limits_and_sizing(prereg, deviant, sizing, prereg.symbols)
    # The registered values pass.
    check_limits_and_sizing(prereg, make_limits(**base), sizing, prereg.symbols)


def _vintage_text(number=1, predecessor=0):
    return ('schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
            '[[entry]]\n'
            f'number = {number}\nsnapshot_digest = "sha256:x"\nsource = "eodhd"\nplan = "p"\n'
            'schema = "trada/price-cache/1"\nretrieval_time = "2026-12-09T00:00:00Z"\n'
            'calendar_hash = "sha256:c"\nscope = "train-1"\nledger_identity = "sha256:l"\n'
            'acceptance_report_digest = "sha256:a"\naccepted_by = "irbux"\n'
            f'accepted_on = "2026-12-09"\nreason = "r"\npredecessor = {predecessor}\n')


def test_vintage_requires_predecessor(tmp_path):
    text = _vintage_text().replace("predecessor = 0\n", "")
    path = tmp_path / "v.toml"
    path.write_text(text)
    with pytest.raises(PreregError, match="predecessor"):
        load_vintages(path)


def test_vintage_numbers_must_be_sequential(tmp_path):
    path = tmp_path / "v.toml"
    path.write_text(_vintage_text(number=2, predecessor=1))  # first entry must be number 1
    with pytest.raises(PreregError, match="sequential"):
        load_vintages(path)


CAL = calendar()


def test_mid_month_view_uses_the_month_end_anchor():
    # A mid-month decision uses the same calendar anchor (the last session of the
    # prior month) as the month-end decision, so the weights match. The view date is
    # not the anchor (S14, A.1, D.6). The old code used the view date and reversed.
    from trada.strategy.base import compute_weights, get_strategy
    strat = get_strategy("trend_rank")
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 28))
    anchor = date(2005, 1, 31)
    bars_a, bars_b = [], []
    for i, d in enumerate(days):
        if d <= anchor:
            a, b = D(100) + D(i), D(120) - D(i)      # AAA up, BBB down in January
        else:
            a, b = D(120) - D(2) * i, D(100) + D(2) * i  # reverse in February
        bars_a.append(regular_bar(d, a, a, a, a))
        bars_b.append(regular_bar(d, b, b, b, b))
    hist = History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars_a), "BBB": tuple(bars_b)})
    params = {"lookback_sessions": 15, "top_k": 1}
    month_end = hist.as_of(anchor, ("AAA", "BBB"))
    mid = hist.as_of(date(2005, 2, 15), ("AAA", "BBB"))
    w_end = compute_weights(strat, month_end, CAL.session_after(anchor), params)
    w_mid = compute_weights(strat, mid, CAL.session_after(date(2005, 2, 15)), params)
    assert w_end["AAA"] == D(1) and w_end["BBB"] == D(0)
    assert dict(w_mid) == dict(w_end)


def test_terminated_fund_gets_weight_zero():
    # A fund with a documented termination known by the decision gets weight 0 even
    # when its last bar is at the anchor and its trend is the strongest (S14). The old
    # code ranked it and bought it.
    from trada.data.events import Termination
    from trada.strategy.base import compute_weights, get_strategy
    strat = get_strategy("trend_rank")
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 28))
    anchor = date(2005, 1, 31)
    bars_a, bars_b = [], []
    for i, d in enumerate(days):
        bars_a.append(regular_bar(d, D(100) + D(i), D(100) + D(i), D(100) + D(i), D(100) + D(i)))
        if d <= anchor:
            b = D(100) + D(3) * i
            bars_b.append(regular_bar(d, b, b, b, b))
    hist = History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars_a), "BBB": tuple(bars_b)},
                   terminations={"BBB": Termination("BBB", anchor)})
    view = hist.as_of(anchor, ("AAA", "BBB"))
    weights = compute_weights(strat, view, CAL.session_after(anchor),
                              {"lookback_sessions": 15, "top_k": 1})
    assert weights["BBB"] == D(0)
    assert weights["AAA"] == D(1)
