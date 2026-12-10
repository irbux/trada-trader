"""Step 2 tests: strict prereg loaders (T61), fold-date check (T24), strategy (T14)."""

from __future__ import annotations

import shutil
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from trada.data.calendar import load_calendar
from trada.prereg import (PreregError, check_calendar, check_fold_dates, evidence_sha256,
                          load_approval, load_registration, load_resolutions)
from trada.strategy.base import StrategyError, WarmupError, compute_weights, get_strategy
from trada.strategy.trend_rank import TrendRank
from trada.data.bars import HistoryView
import trada.data

REPO = Path(__file__).resolve().parent.parent
PREREG = REPO / "prereg"
CAL_PATH = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"
D = Decimal


@pytest.fixture(scope="module")
def prereg():
    return load_registration(PREREG / "base-trend-001.toml")


@pytest.fixture(scope="module")
def calendar():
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
