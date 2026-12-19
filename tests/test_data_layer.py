"""Step 1 tests: calendar, bars, total-return index, quality, cache, synthetic (T3, T4,
T24, T41-T45, T49, T89)."""

from __future__ import annotations

import json
from datetime import date, time
from decimal import Decimal
from pathlib import Path

import pytest

import trada.data
from trada.data.bars import Bar, carried_mark, History, regular_bar, total_return_series
from trada.data.cache import (
    _csv_bytes,
    BAR_COLUMNS,
    bar_content_digest,
    bar_to_row,
    CACHE_SCHEMA,
    CacheError,
    event_content_digest,
    events_to_rows,
    generation_digest,
    GenerationMeta,
    PinnedReader,
    read_current,
    write_generation,
)
from trada.data.calendar import CalendarError, check_t24, compute_folds, load_calendar
from trada.data.events import Dividend, EventError, is_known_before_open, Split
from trada.data.quality import QualityThresholds, Resolution, run_quality_checks
from trada.data.synthetic import build_synthetic_history, load_fixture, SyntheticError

from tests.support.backtest import calendar, make_prereg


D = Decimal


CAL_PATH = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"


TH = QualityThresholds(D("0.20"), D("0.10"), 5, D("0.01"), D("100"),
                       D("0.001"), D("0.002"), D("0.005"))


@pytest.fixture(scope="module", name="calendar")
def calendar_fixture():
    return load_calendar(CAL_PATH)


def test_t24_yearly_counts(calendar):
    check_t24(calendar)  # raises on a mismatch
    counts = calendar.yearly_counts()
    assert counts[2005] == 252 and counts[2025] == 250
    assert len(calendar.sessions) == 5785


def test_t24_fold_dates_match_design(calendar):
    folds = compute_folds(calendar, train_sessions=1260, gap_sessions=5, test_sessions=252,
                          step_sessions=252, first_train_open=date(2006, 2, 1), count=15)
    assert [f.train_start.isoformat() for f in folds] == [
        "2006-02-01", "2007-02-02", "2008-02-04", "2009-02-03", "2010-02-03",
        "2011-02-02", "2012-02-02", "2013-02-05", "2014-02-05", "2015-02-05",
        "2016-02-05", "2017-02-06", "2018-02-06", "2019-02-07", "2020-02-07"]
    assert [f.test_start.isoformat() for f in folds] == [
        "2011-02-09", "2012-02-09", "2013-02-12", "2014-02-12", "2015-02-12",
        "2016-02-12", "2017-02-13", "2018-02-13", "2019-02-14", "2020-02-14",
        "2021-02-16", "2022-02-14", "2023-02-15", "2024-02-16", "2025-02-20"]
    assert folds[-1].test_end == date(2026, 2, 20)


def test_calendar_navigation(calendar):
    assert calendar.is_session_day(date(2005, 1, 3))
    assert not calendar.is_session_day(date(2007, 1, 2))  # Ford closure
    assert calendar.session_before(date(2007, 1, 3)) == date(2006, 12, 29)
    assert calendar.last_session_of_month(2006, 1) == date(2006, 1, 31)
    assert calendar.is_month_end(date(2006, 1, 31))
    assert calendar.first_session_of_month(2006, 2) == date(2006, 2, 1)


def test_calendar_hash_is_stable(calendar):
    assert calendar.sha256 == "ce1edb44900e482adae86a92acda3bd437912d3810364553411a5108cb5f107d"


def test_calendar_rejects_bad_file(tmp_path):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"name": "XNYS"}))
    with pytest.raises(CalendarError):
        load_calendar(bad)


def _bars(prices, start=date(2005, 1, 3)):
    from trada.data.calendar import ExchangeCalendar
    days = [date(2005, 1, 3 + i) for i in range(len(prices))]
    return tuple(regular_bar(d, D(p), D(p), D(p), D(p)) for d, p in zip(days, prices))


def _history(prices, symbol="AAA", dividends=(), splits=()):
    cal = load_calendar(CAL_PATH)
    bars = _bars(prices)
    return History(calendar=cal, start=bars[0].day, bars={symbol: bars},
                   dividends={symbol: tuple(dividends)}, splits={symbol: tuple(splits)})


def test_t89_bar_has_no_time_field():
    fields = set(Bar.__dataclass_fields__)
    assert "day" in fields
    assert not any("time" in f for f in fields)


def test_t3_view_has_no_later_bar_and_no_volume(calendar):
    bars = tuple(regular_bar(d, D(100), D(101), D(99), D(100), D(1000))
                 for d in calendar.sessions_between(date(2005, 1, 3), date(2005, 3, 1)))
    hist = History(calendar=calendar, start=date(2005, 1, 3), bars={"AAA": bars})
    view = hist.as_of(date(2005, 2, 1))
    assert view.decision_session == date(2005, 2, 1)
    assert all(d <= date(2005, 2, 1) for d in view.symbol_dates("AAA"))
    assert not hasattr(view, "volume")
    assert "volume" not in dir(view)


def test_t4_total_return_index_is_forward(calendar):
    # A dividend of 2 on day 3 and a 2-for-1 split on day 5.
    days = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))
    prices = [D(100), D(101), D(102), D(100), D(101), D(50), D(51)]
    bars = tuple(regular_bar(d, p, p, p, p) for d, p in zip(days, prices))
    div = Dividend("AAA", days[3], D(2), pay_date=days[5], announced_on=days[0], evidence_kind="date_only")
    spl = Split("AAA", days[5], D(2), D(1), announced_on=days[0], evidence_kind="date_only")
    tr = total_return_series(bars, (div,), (spl,))
    # The index at day 2 (before the dividend) does not change when a later event changes.
    tr_no_events = total_return_series(bars, (), ())
    assert tr[2] == tr_no_events[2]
    # On the split day the index does not jump: F*close = 2*50 = 100 ~ prior 101.
    assert abs(tr[5] / tr[4] - D(1)) < D("0.02")


def test_t41_clean_data_passes(calendar):
    hist = _history([100, 101, 102, 103, 104])
    report = run_quality_checks(hist, TH, required_start=date(2005, 1, 3),
                                required_end=date(2005, 1, 7))
    # Coverage expects every calendar session in the range; our bars use 5 consecutive
    # calendar days which include a weekend, so restrict to actual sessions.
    sessions = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:5]
    # Clean data carries the vendor adjusted close at every valid close (ruling L-3).
    bars = tuple(regular_bar(d, D(100 + i), D(101 + i), D(99 + i), D(100 + i), D(1000), D(100 + i))
                 for i, d in enumerate(sessions))
    hist = History(calendar=calendar, start=sessions[0], bars={"AAA": bars})
    report = run_quality_checks(hist, TH, required_start=sessions[0], required_end=sessions[-1])
    assert report.ok, [i.detail for i in report.issues]


def test_t41_move_flag_and_split_no_flag(calendar):
    sessions = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    # +25% move gives a flag.
    bars = tuple(regular_bar(d, p, p, p, p) for d, p in zip(sessions, [D(100), D(125), D(125)]))
    hist = History(calendar=calendar, start=sessions[0], bars={"AAA": bars})
    report = run_quality_checks(hist, TH, required_start=sessions[0], required_end=sessions[-1])
    assert any(i.check == 3 and i.is_flag for i in report.issues)
    # -25% on a split date with F=0.8 gives abs(0.8*75/100 - 1) = 0.4 -> flag;
    # a real 3% move on a 2-for-1 split date gives no flag.
    bars2 = (regular_bar(sessions[0], D(100), D(100), D(100), D(100)),
             regular_bar(sessions[1], D(51.5), D(51.5), D(51.5), D(51.5)))
    spl = Split("AAA", sessions[1], D(2), D(1), announced_on=sessions[0], evidence_kind="date_only")
    hist2 = History(calendar=calendar, start=sessions[0], bars={"AAA": bars2}, splits={"AAA": (spl,)})
    rep2 = run_quality_checks(hist2, TH, required_start=sessions[0], required_end=sessions[-1])
    assert not any(i.check == 3 and i.day == sessions[1] for i in rep2.issues)


def test_t42_bad_split_and_negative_distribution_rejected(calendar):
    sessions = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:2]
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in sessions)
    with pytest.raises(EventError):
        Split("AAA", sessions[1], D(0), D(1))
    with pytest.raises(EventError):
        Dividend("AAA", sessions[1], D(-1))
    # A factor outside the range is a check-4 error that a confirmation cannot clear.
    spl = Split("AAA", sessions[1], D(200), D(1), announced_on=sessions[0], evidence_kind="date_only")
    hist = History(calendar=calendar, start=sessions[0], bars={"AAA": bars}, splits={"AAA": (spl,)})
    rep = run_quality_checks(hist, TH, required_start=sessions[0], required_end=sessions[-1])
    errors = [i for i in rep.issues if i.check == 4]
    assert errors
    res = Resolution("confirm_reported_value", errors[0].record_digest, "issuer", "sme", "sha256:x", author="impl")
    assert rep.unresolved((res,))  # still blocked


def test_t43_resolution_needs_source_reviewer_digest(calendar):
    sessions = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:2]
    bars = (regular_bar(sessions[0], D(100), D(100), D(100), D(100)),
            regular_bar(sessions[1], D(130), D(130), D(130), D(130)))
    hist = History(calendar=calendar, start=sessions[0], bars={"AAA": bars})
    rep = run_quality_checks(hist, TH, required_start=sessions[0], required_end=sessions[-1])
    flag = next(i for i in rep.issues if i.is_flag)
    good = Resolution("confirm_reported_value", flag.record_digest, "issuer", "sme", "sha256:x", author="impl")
    assert not any(i.record_digest == flag.record_digest for i in rep.unresolved((good,)))
    for bad in (
        Resolution("confirm_reported_value", flag.record_digest, "", "sme", "sha256:x", author="impl"),
        Resolution("confirm_reported_value", flag.record_digest, "issuer", "", "sha256:x", author="impl"),
        Resolution("confirm_reported_value", "sha256:wrong", "issuer", "sme", "sha256:x", author="impl"),
        Resolution("not_a_kind", flag.record_digest, "issuer", "sme", "sha256:x", author="impl"),
        Resolution("confirm_reported_value", flag.record_digest, "issuer", "impl", "sha256:x", author="impl"),
    ):
        assert any(i.record_digest == flag.record_digest for i in rep.unresolved((bad,)))


def _meta(source: str = "eodhd") -> GenerationMeta:
    return GenerationMeta(source, "All World", "2026-12-08", "2026-12-09T00:00:00Z",
                          "2026-12-04", "XNYS", 1, "ce1edb44")


def test_t44_generations_isolation_and_crash(tmp_path, calendar):
    sessions = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    bars1 = {"AAA": tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in sessions)}
    write_generation(tmp_path, "g1", _meta(), bars=bars1)
    reader = PinnedReader(tmp_path, "eodhd")
    assert reader.generation_id == "g1"
    assert reader.bars("AAA")[0].close == D(100)
    # Write generation 2 but do not switch CURRENT (simulate a crash before the rename).
    bars2 = {"AAA": tuple(regular_bar(d, D(200), D(200), D(200), D(200)) for d in sessions)}
    base = tmp_path / "v1" / "eodhd"
    gen2 = base / "generations" / "g2"
    (gen2 / "bars").mkdir(parents=True)
    from trada.data.cache import BAR_COLUMNS, _csv_bytes, bar_to_row
    raw = _csv_bytes(BAR_COLUMNS, [bar_to_row(b) for b in bars2["AAA"]])
    (gen2 / "bars" / "AAA.csv").write_bytes(raw)
    # CURRENT still points at g1.
    assert read_current(tmp_path, "eodhd") == "g1"
    reader2 = PinnedReader(tmp_path, "eodhd")
    assert reader2.bars("AAA")[0].close == D(100)  # sees no g2 file


def test_t45_content_digest_ignores_volume_and_vendor_adj_close():
    row = {"date": "2005-01-03", "bar_class": "regular", "open": "100", "high": "101",
           "low": "99", "close": "100", "volume": "1000", "vendor_adj_close": "100"}
    base = bar_content_digest([row])
    restated = {**row, "volume": "2000", "vendor_adj_close": "50"}
    assert bar_content_digest([restated]) == base
    changed_close = {**row, "close": "101"}
    assert bar_content_digest([changed_close]) != base
    changed_class = {**row, "bar_class": "no_trade"}
    assert bar_content_digest([changed_class]) != base
    ev = {"kind": "dividend", "ex_date": "2005-01-03", "pay_date": "2005-01-10",
          "record_date": "", "amount": "1", "split_new": "", "split_old": "",
          "announced_on": "2004-12-20", "announcement_evidence_kind": "date_only"}
    ev_base = event_content_digest([ev])
    assert event_content_digest([{**ev, "amount": "2"}]) != ev_base


def test_t49_second_reader_and_unknown_schema(tmp_path, calendar):
    sessions = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:2]
    bars = {"AAA": tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in sessions)}
    write_generation(tmp_path, "g1", _meta(), bars=bars)
    # A second reader that uses only the format document: read CURRENT, then the files.
    gen_id = (tmp_path / "v1" / "eodhd" / "CURRENT").read_text().strip()
    manifest = json.loads((tmp_path / "v1" / "eodhd" / "generations" / gen_id / "manifest.json").read_text())
    assert manifest["schema"] == CACHE_SCHEMA
    reader = PinnedReader(tmp_path, "eodhd", gen_id)
    assert reader.bars("AAA")[0].close == D(100)
    # Unknown schema is refused.
    manifest["schema"] = "trada/price-cache/99"
    (tmp_path / "v1" / "eodhd" / "generations" / gen_id / "manifest.json").write_text(json.dumps(manifest))
    with pytest.raises(CacheError):
        PinnedReader(tmp_path, "eodhd", gen_id)


def test_synthetic_builder_is_seeded(calendar, tmp_path):
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA", "BBB"],
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(fixture))
    loaded = load_fixture(path)
    h1 = build_synthetic_history(loaded, calendar, start=date(2005, 1, 3), end=date(2005, 6, 30))
    h2 = build_synthetic_history(loaded, calendar, start=date(2005, 1, 3), end=date(2005, 6, 30))
    assert h1.bars_of("AAA") == h2.bars_of("AAA")
    assert h1.bars_of("AAA") != h1.bars_of("BBB")
    assert all(b.bar_class == "regular" for b in h1.bars_of("AAA"))


def test_carried_mark_sme_example(calendar):
    sessions = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))
    # M = 100 on day 0; distribution 2 per old share and 2-for-1 split on day 2.
    bars = (regular_bar(sessions[0], D(100), D(100), D(100), D(100)),
            regular_bar(sessions[1], D(100), D(100), D(100), D(100)),
            regular_bar(sessions[2], D(49), D(49), D(49), D(49)))
    div = Dividend("AAA", sessions[2], D(1), pay_date=sessions[3], announced_on=sessions[0], evidence_kind="date_only")
    spl = Split("AAA", sessions[2], D(2), D(1), announced_on=sessions[0], evidence_kind="date_only")
    # Carried mark at day 2 from M=100 (day 0 stale), D=2, F=2 -> 49.
    mark = carried_mark(bars[:1], (div,), (spl,), execution_session=sessions[2], decision_session=sessions[1])
    assert mark == D(49)


def test_known_before_open_rule():
    from datetime import time
    d = date(2005, 1, 5)
    assert is_known_before_open(date(2005, 1, 4), "date_only", d)
    assert not is_known_before_open(date(2005, 1, 5), "date_only", d)
    # A timed notice on d is known only before the close of d (R2).
    assert is_known_before_open(date(2005, 1, 5), "date_time", d, time(15, 0), time(16, 0))
    assert not is_known_before_open(date(2005, 1, 5), "date_time", d, time(17, 0), time(16, 0))
    # A date_time kind with no time cannot establish that it was before the close.
    assert not is_known_before_open(date(2005, 1, 5), "date_time", d)
    assert not is_known_before_open(None, None, d)
    assert not is_known_before_open(date(2005, 1, 6), "date_time", d, time(15, 0), time(16, 0))


def test_r2_known_terms_uses_the_early_close(calendar):
    from datetime import time
    # 2005-11-25 is a scheduled early close at 13:00.
    d = date(2005, 11, 25)
    assert calendar.close_time(d) == time(13, 0)
    assert calendar.close_time(date(2005, 11, 23)) == time(16, 0)
    # A notice at 14:00 on the early-close day is AFTER the close: not known.
    assert not is_known_before_open(d, "date_time", d, time(14, 0), calendar.close_time(d))
    # The same notice before a regular 16:00 close is known.
    assert is_known_before_open(date(2005, 11, 23), "date_time", date(2005, 11, 23),
                                  time(14, 0), calendar.close_time(date(2005, 11, 23)))


def test_r15_split_on_no_trade_bar_gives_no_false_return(calendar):
    days = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:4]
    # A 2-for-1 split on a no-trade session: the index must not jump (R15/S8).
    bars = (regular_bar(days[0], D(100), D(100), D(100), D(100)),
            regular_bar(days[1], D(100), D(100), D(100), D(100)),
            Bar(days[2], "no_trade"),
            regular_bar(days[3], D(50), D(50), D(50), D(50)))
    spl = Split("AAA", days[2], D(2), D(1), announced_on=days[0], evidence_kind="date_only")
    tr = total_return_series(bars, (), (spl,))
    assert tr[2] == tr[1]                       # no economic gain on the split
    assert abs(tr[3] / tr[2] - D(1)) < D("1e-9")  # the next regular close at 50 carries flat


def test_r15_carried_mark_on_current_basis(calendar):
    days = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:4]
    bars = (regular_bar(days[0], D(100), D(100), D(100), D(100)),
            regular_bar(days[1], D(100), D(100), D(100), D(100)),
            Bar(days[2], "no_trade"))
    spl = Split("AAA", days[2], D(2), D(1), announced_on=days[0], evidence_kind="date_only")
    mark = carried_mark(bars, (), (spl,), execution_session=days[2], decision_session=days[1])
    assert mark == D(50)  # 100 on the old basis / 2 = 50 on the current basis


def test_q4_split_settlement_terms_round_trip(tmp_path, calendar):
    from datetime import time
    days = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    spl = Split("AAA", days[1], D(2), D(1), announced_on=days[0], evidence_kind="date_time",
                announced_at=time(15, 0), cash_in_lieu=True,
                cash_in_lieu_pay_date=days[2], cash_in_lieu_amount=D("0.50"))
    div = Dividend("AAA", days[1], D(1), pay_date=days[2], announced_on=days[0],
                   evidence_kind="date_time", announced_at=time(9, 30))
    bars = {"AAA": tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)}
    write_generation(tmp_path, "g1", _meta(), bars=bars, splits={"AAA": (spl,)},
                     dividends={"AAA": (div,)})
    reader = PinnedReader(tmp_path, "eodhd")
    rdiv, rspl, _ = reader.events("AAA")
    assert rspl[0].cash_in_lieu is True                 # the flag survives the cache (S8)
    assert rspl[0].cash_in_lieu_pay_date == days[2]
    assert rspl[0].cash_in_lieu_amount == D("0.50")
    assert rspl[0].announced_at == time(15, 0)
    assert rdiv[0].announced_at == time(9, 30)


def test_r22_reused_generation_id_refused(tmp_path, calendar):
    days = calendar.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:2]
    bars = {"AAA": tuple(regular_bar(d, D(100), D(100), D(100), D(100)) for d in days)}
    write_generation(tmp_path, "g1", _meta(), bars=bars)
    pinned = PinnedReader(tmp_path, "eodhd")
    with pytest.raises(CacheError):
        write_generation(tmp_path, "g1", _meta(), bars=bars)  # a reused id is refused
    # The pinned generation is unchanged.
    again = PinnedReader(tmp_path, "eodhd")
    assert again.bars("AAA") == pinned.bars("AAA")
    assert read_current(tmp_path, "eodhd") == "g1"


CAL = calendar()


def test_no_trade_event_day_raises_an_adjustment_issue():
    # A dividend whose ex-date is a no_trade bar has no close to compare. The check
    # must flag the missing vendor adjustment evidence, not pass silently (F-1).
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 31))
    ex = date(2005, 1, 10)
    bars = tuple(Bar(d, "no_trade") if d == ex else regular_bar(d, D(100), D(100), D(100), D(100))
                 for d in days)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 1, 15),
                   announced_on=date(2005, 1, 3), evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, dividends={"AAA": (div,)})
    report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                required_end=days[-1], required_symbols=("AAA",))
    assert any(i.check == 6 and i.day == ex for i in report.issues)


def test_quality_requires_the_registered_universe():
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


def test_public_synthetic_route_refuses_handcrafted_bars():
    fixture = {"schema": "trada/synthetic/1", "seed": 7, "symbols": ["AAA"],
               "bars": {"AAA": [{"date": "2005-01-03", "open": "100", "high": "100",
                                 "low": "100", "close": "100"}]}}
    with pytest.raises(SyntheticError):
        build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 1, 10))
    # An isolated unit test may still build a handcrafted history explicitly.
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2005, 1, 10),
                                   allow_explicit=True)
    assert hist.bars_of("AAA")[0].close == D(100)


def test_runner_applies_a_reviewed_resolution():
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


def test_factual_correction_does_not_clear_an_uncorrected_error():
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


def test_no_eligible_price_bar_gives_a_quality_flag():
    # A session with volume and no eligible price is a quality flag (C.2, T39, S10).
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 14))[:3]
    bars = (regular_bar(days[0], D(100), D(100), D(100), D(100)),
            Bar(days[1], "no_eligible_price", volume=D(1000)),
            regular_bar(days[2], D(100), D(100), D(100), D(100)))
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars})
    report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                required_end=days[-1], required_symbols=("AAA",))
    assert any(i.is_flag and i.symbol == "AAA" and i.day == days[1] for i in report.issues)


def test_synthetic_fixture_preserves_the_announcement_time():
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


def test_missing_event_day_adjustment_is_flagged():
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


def test_intermediate_event_header_reads(tmp_path):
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


def test_confirmation_does_not_cross_clear_changed_prices():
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


REPO = Path(__file__).resolve().parent.parent


def test_changed_open_invalidates_the_confirmation():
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


def test_cache_document_states_the_rate_units():
    text = (REPO / "docs" / "price-cache.md").read_text()
    assert "USD for each NEW share on the\n  ex-date basis" in text
    assert "USD for each share on the termination-day share basis" in text
    assert "rounded half up to the cent" in text


@pytest.mark.parametrize(
    "text",
    [
        "1e300000000",
        "1E+1000000",
        "0",
        "0.00",
        "Infinity",
        "10000000000",
        "１２",
        "1.1234567890123456789",
    ],
)
def test_invalid_bar_price_before_decimal(text: str) -> None:
    from trada.data.cache import BarPriceFormatError, row_to_bar

    row = bar_to_row(Bar(date(2010, 1, 4), "regular"))
    row["open"] = text
    with pytest.raises(
        BarPriceFormatError, match="^invalid delivered price for 2010-01-04 open$"
    ):
        row_to_bar(row)


def test_invalid_bar_price_leaves_decimal_flags_clear() -> None:
    from decimal import InvalidOperation, localcontext

    from trada.data.cache import BarPriceFormatError, row_to_bar

    text = "1e99999999999999999999999999"
    row = bar_to_row(Bar(date(2010, 1, 4), "regular"))
    row["open"] = text
    with localcontext() as ctx:
        ctx.traps[InvalidOperation] = False
        ctx.clear_flags()
        with pytest.raises(BarPriceFormatError):
            row_to_bar(row)
        assert not ctx.flags[InvalidOperation]
        Decimal(text)
        assert ctx.flags[InvalidOperation]


@pytest.mark.parametrize("kind", ["no_trade", "no_eligible_price"])
def test_empty_bar_prices_and_zero_volume(kind: str) -> None:
    from trada.data.cache import row_to_bar

    bar = Bar(date(2010, 1, 4), kind, volume=D(0))
    assert row_to_bar(bar_to_row(bar)) == bar


def test_bar_price_limits_and_optional_adjusted_close() -> None:
    from trada.data.cache import row_to_bar

    bar = Bar(
        date(2010, 1, 4),
        "regular",
        D("1"),
        D("9999999999.999999999999999999"),
        D("0.000000000000000001"),
        D("1.5"),
        D(10),
    )
    assert row_to_bar(bar_to_row(bar)) == bar


@pytest.mark.parametrize("cutoff", ["20110201", "2011-W05-2"])
def test_pinned_reader_compares_cutoff_dates(tmp_path: Path, cutoff: str) -> None:
    from trada.data.cache import _file_entry

    last = regular_bar(date(2011, 2, 1), D(100), D(100), D(100), D(100))
    later = date(2011, 2, 2)
    manifest = write_generation(
        tmp_path,
        "g1",
        _meta(),
        bars={"IEF": (last,)},
        splits={"IEF": (Split("IEF", later, D(2), D(1)),)},
    )
    folder = tmp_path / "v1" / "eodhd" / "generations" / "g1"
    rows = [
        bar_to_row(last),
        dict(bar_to_row(last), date=later.isoformat(), high="0100.00"),
    ]
    raw = _csv_bytes(BAR_COLUMNS, rows)
    (folder / "bars" / "IEF.csv").write_bytes(raw)
    entry = next(e for e in manifest["files"] if e["kind"] == "bars")
    entry.update(_file_entry("IEF", "bars", rows, raw, BAR_COLUMNS))
    manifest["cutoff_session"] = cutoff
    manifest["generation_digest"] = generation_digest(manifest)
    (folder / "manifest.json").write_text(json.dumps(manifest))

    reader = PinnedReader(tmp_path, "eodhd")
    assert reader.bars("IEF") == (last,)
    assert reader.events("IEF") == ((), (), ())


@pytest.mark.parametrize("cutoff", ["2011-02-30", 20110201])
def test_pinned_reader_rejects_invalid_cutoff(tmp_path: Path, cutoff: object) -> None:
    manifest = write_generation(tmp_path, "g1", _meta(), bars={})
    manifest["cutoff_session"] = cutoff
    manifest["generation_digest"] = generation_digest(manifest)
    path = tmp_path / "v1" / "eodhd" / "generations" / "g1" / "manifest.json"
    path.write_text(json.dumps(manifest))
    with pytest.raises(CacheError, match="cutoff"):
        PinnedReader(tmp_path, "eodhd")


def _append_cache_rows(folder: Path, kind: str, extra: list[dict[str, str]]) -> None:
    import csv

    from trada.data.cache import EVENT_COLUMNS, _file_entry

    path = folder / kind / "SPY.csv"
    columns = BAR_COLUMNS if kind == "bars" else EVENT_COLUMNS
    with path.open(newline="") as source:
        rows = list(csv.DictReader(source))
    rows.extend({key: row.get(key, "") for key in columns} for row in extra)
    raw = _csv_bytes(columns, rows)
    path.chmod(0o644)
    path.write_bytes(raw)
    manifest = folder / "manifest.json"
    doc = json.loads(manifest.read_bytes())
    entry = next(e for e in doc["files"] if e["kind"] == kind and e["symbol"] == "SPY")
    entry.update(_file_entry("SPY", kind, rows, raw, columns))
    doc["generation_digest"] = generation_digest(doc)
    manifest.chmod(0o644)
    manifest.write_text(json.dumps(doc))


def _dated_cache(tmp_path: Path) -> tuple[Path, Bar]:
    from dataclasses import replace

    last = regular_bar(date(2011, 2, 1), D(100), D(100), D(100), D(100))
    meta = replace(_meta(), cutoff_session=last.day.isoformat())
    write_generation(tmp_path, "g1", meta, bars={"SPY": (last,)})
    return tmp_path / "v1" / "eodhd" / "generations" / "g1", last


@pytest.mark.parametrize(
    "raw",
    [
        "2011-02-02 ",
        " 20110202",
        "2011-W05-3 ",
        "2011-02-02T00:00:00Z",
        "2011-02-02 16:00:00",
        "20110202T000000Z",
        "2011-02-30",
        "2011/02/02",
        "2011-02-02Z",
        "20110230",
        "not-a-date",
    ],
)
def test_reader_skips_unusable_later_dates(tmp_path: Path, raw: str) -> None:
    folder, last = _dated_cache(tmp_path)
    _append_cache_rows(
        folder, "bars", [dict(bar_to_row(last), date=raw, high="0100.00")]
    )
    _append_cache_rows(
        folder,
        "events",
        [
            {
                "kind": "dividend",
                "ex_date": raw,
                "amount": "1",
                "announced_on": "2011-01-25" if raw != "not-a-date" else "",
            }
        ],
    )
    reader = PinnedReader(tmp_path, "eodhd")
    assert reader.bars("SPY") == (last,)
    assert reader.events("SPY") == ((), (), ())


@pytest.mark.parametrize(
    "kind,row",
    [
        ("bars", {"date": "2006-03-15 "}),
        ("bars", {"date": "2011-02-01T00:00:00Z"}),
        ("bars", {"date": "20060230"}),
        ("events", {"ex_date": "2006-03-15 "}),
        ("events", {"ex_date": "", "pay_date": "2006-03-30"}),
        ("events", {"ex_date": "not-a-date", "pay_date": "2006-03-30"}),
        ("events", {"ex_date": " ", "record_date": "2006-03-15 "}),
        ("events", {"ex_date": "?", "announced_on": "2011-01-25"}),
        ("events", {"ex_date": "?", "cash_in_lieu_pay_date": "2006-03-30"}),
        ("events", {"ex_date": "?", "cash_in_lieu_announced_on": "2006/03/15"}),
    ],
)
def test_reader_refuses_bad_training_date(
    tmp_path: Path, kind: str, row: dict[str, str]
) -> None:
    from trada.data import cache

    folder, _ = _dated_cache(tmp_path)
    _append_cache_rows(folder, kind, [row])
    with pytest.raises(
        CacheError, match=f"^invalid training {kind[:-1]} date for SPY$"
    ) as exc:
        PinnedReader(tmp_path, "eodhd")
    assert isinstance(exc.value, cache.CacheDateFormatError)
