"""Regression tests for PR #6 review round 1 (prereg, config, quality, synthetic).

Each test fails on commit 47e0186 and passes after the fix.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from trada.data.bars import History, regular_bar
from trada.data.quality import QualityThresholds, run_quality_checks
from trada.data.synthetic import SyntheticError, build_synthetic_history
from trada.prereg import (PreregError, check_limits_and_sizing, load_registration, load_vintages)
from tests.support.backtest import D, calendar, make_limits

REPO = Path(__file__).resolve().parent.parent
PREREG = REPO / "prereg" / "base-trend-001.toml"
CAL = calendar()
TH = QualityThresholds(D("0.20"), D("0.10"), 5, D("0.01"), D("100"),
                       D("0.001"), D("0.002"), D("0.005"))


def test_r19_decimal_field_rejects_an_integer(tmp_path):
    text = PREREG.read_text()
    bad = text.replace('initial_equity_usd = "300"', "initial_equity_usd = 300", 1)
    path = tmp_path / "bad.toml"
    path.write_text(bad)
    with pytest.raises(PreregError, match="decimal string"):
        load_registration(path)


def test_r5_s4_limits_compare_buy_reserve_and_price_deviation():
    prereg = load_registration(PREREG)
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


def test_r19_vintage_requires_predecessor(tmp_path):
    text = _vintage_text().replace("predecessor = 0\n", "")
    path = tmp_path / "v.toml"
    path.write_text(text)
    with pytest.raises(PreregError, match="predecessor"):
        load_vintages(path)


def test_r19_vintage_numbers_must_be_sequential(tmp_path):
    path = tmp_path / "v.toml"
    path.write_text(_vintage_text(number=2, predecessor=1))  # first entry must be number 1
    with pytest.raises(PreregError, match="sequential"):
        load_vintages(path)


def test_r13_s14_quality_requires_the_registered_universe():
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)
    # A SPY-only history must not pass when the universe requires more symbols.
    hist = History(calendar=CAL, start=days[0], bars={"SPY": bars})
    report = run_quality_checks(hist, TH, required_start=days[0], required_end=days[-1],
                                required_symbols=("SPY", "IJR"))
    assert any(i.check == 1 and i.symbol == "IJR" for i in report.issues)
    # An empty history fails the full required window.
    empty = History(calendar=CAL, start=days[0], bars={})
    rep2 = run_quality_checks(empty, TH, required_start=days[0], required_end=days[-1],
                              required_symbols=("SPY",))
    assert not rep2.ok


def test_r16_public_synthetic_route_refuses_handcrafted_bars():
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "bars": {"AAA": [{"date": "2005-01-03", "open": "100", "high": "100",
                                 "low": "100", "close": "100"}]}}
    with pytest.raises(SyntheticError):
        build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 1, 10))
    # An isolated unit test may still build a handcrafted history explicitly.
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 1, 10),
                                   allow_explicit=True)
    assert hist.bars_of("AAA")[0].close == D(100)


def test_r18_s14_runner_applies_a_reviewed_resolution():
    from trada.research.runner import _quality
    from trada.data.quality import Resolution
    from trada.backtest.engine import BacktestError
    from tests.support.backtest import make_prereg
    p = make_prereg(symbols=("AAA",))
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 2, 10))
    bars = []
    price = D(100)
    for d in days:
        if d == date(2005, 2, 2):
            price = D(300)  # one close-to-close return flag (check 3)
        bars.append(regular_bar(d, price, price, price, price, D(1000), price))
        price += D("0.01")  # a small drift avoids an equal-closes run
    hist = History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars)})
    rep = run_quality_checks(hist, p.quality, required_start=days[0], required_end=days[-1],
                             required_symbols=p.symbols)
    flags = [i for i in rep.issues if i.is_flag and i.check == 3]
    assert len(flags) == 1
    res = Resolution("confirm_reported_value", flags[0].record_digest, "vendor", "qa",
                     "sha256:rep", "irbux")
    # Without the resolution the runner refuses the unresolved flag.
    with pytest.raises(BacktestError):
        _quality(hist, p, required_start=days[0], required_end=days[-1])
    # With the reviewed resolution applied, the named flag is cleared.
    _quality(hist, p, required_start=days[0], required_end=days[-1], resolutions=(res,))
