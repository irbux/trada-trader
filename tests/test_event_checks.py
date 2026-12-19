"""Corporate event checks on vendor data: dividends, splits and their notice dates."""

import json
from dataclasses import replace
from datetime import date, time
from decimal import Decimal as D

import pytest

import trada_fetch
from trada.data.bars import History, regular_bar
from trada.data.events import Dividend, Split, Termination
from trada.data.quality import run_quality_checks
from trada.prereg import load_registration
from trada_fetch.source import EodhdSource, FakeOpener

from tests.support.backtest import calendar
from tests.support.fetch_env import (
    _bars,
    _delivery,
    _env,
    _passing_fetch_env,
    _snapshot,
    _SplitSource,
    _SyntheticSource,
    CUTOFF,
    EX,
    REPO,
)
from tests.test_research_cli import PREREG


CAL = calendar()


def test_undocumented_visible_split_fails_the_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=None)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_documented_visible_split_passes_the_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=date(2006, 5, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 0


def _split_history(split):
    p = load_registration(PREREG)
    days = CAL.sessions_between(date(2005, 1, 3), split.ex_date)
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100), D(1000), D(100)) for d in days)
    return History(calendar=CAL, start=days[0], bars={"SPY": bars}, splits={"SPY": (split,)}), p


def test_check11_timed_notice_after_an_early_close_is_not_known():
    early = next(e for e in CAL.early_closes if date(2005, 1, 3) <= e.day <= date(2011, 2, 1))
    d = early.day
    ex = CAL.session_after(d)
    close_t = CAL.close_time(d)
    late = Split("SPY", ex, D(1), D(2), announced_on=d, evidence_kind="date_time",
                 announced_at=time(close_t.hour + 1, 0))
    hist, p = _split_history(late)
    report = run_quality_checks(hist, p.quality, required_start=date(2005, 1, 3),
                                required_end=ex, required_symbols=("SPY",), notice_check=True)
    assert any(i.check == 11 for i in report.issues)
    before = Split("SPY", ex, D(1), D(2), announced_on=d, evidence_kind="date_time",
                   announced_at=time(close_t.hour - 1, 0))
    hist2, _ = _split_history(before)
    report2 = run_quality_checks(hist2, p.quality, required_start=date(2005, 1, 3),
                                 required_end=ex, required_symbols=("SPY",), notice_check=True)
    assert not any(i.check == 11 for i in report2.issues)


def test_documented_settlement_with_no_notice_stops():
    split = Split("SPY", EX, D(1), D(2), announced_on=date(2006, 5, 1), evidence_kind="date_only",
                  cash_in_lieu=True, cash_in_lieu_pay_date=date(2006, 6, 10),
                  cash_in_lieu_amount=D(40), cash_in_lieu_announced_on=None)
    hist, p = _split_history(split)
    report = run_quality_checks(hist, p.quality, required_start=date(2005, 1, 3),
                                required_end=EX, required_symbols=("SPY",), notice_check=True)
    assert any(i.check == 11 and "no notice date" in i.detail for i in report.issues)


def test_termination_row_is_unsupported():
    p = load_registration(PREREG)
    days = CAL.sessions_between(date(2005, 1, 3), date(2006, 6, 1))
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100), D(1000), D(100)) for d in days)
    hist = History(calendar=CAL, start=days[0], bars={"SPY": bars},
                   terminations={"SPY": Termination("SPY", date(2006, 6, 1), D(25))})
    report = run_quality_checks(hist, p.quality, required_start=date(2005, 1, 3),
                                required_end=date(2006, 6, 1), required_symbols=("SPY",), notice_check=True)
    assert any(i.check == 8 and "not supported" in i.detail for i in report.issues)


def test_undatable_training_dividend_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    replies = src._opener.responses
    event = {"declarationDate": "2008-01-10", "recordDate": "2008-01-15",
             "paymentDate": "2008-01-30", "currency": "USD", "unadjustedValue": "0.08", "date": None}
    for url in list(replies):
        if "/div/SPY?" in url:
            replies[url] = json.dumps([event]).encode()
    rc, out, err = _bars(EodhdSource(FakeOpener(replies)))
    assert rc == 64, (rc, out, err)
    assert not (research / "snapshots" / "vintage-1").exists()


def test_noncash_due_bill_dividend_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    replies = src._opener.responses
    event = {"declarationDate": "2006-03-08", "recordDate": "2006-03-02",
             "paymentDate": "2006-03-15", "currency": "USD", "unadjustedValue": "0.08",
             "date": "2006-02-28", "distribution_type": "non_cash", "due_bill": True}
    for url in list(replies):
        if "/div/SPY?" in url:
            replies[url] = json.dumps([event]).encode()
    rc, out, err = _bars(EodhdSource(FakeOpener(replies)))
    assert rc == 64, (rc, out, err)


def _drop_adj(p, *, only_last=False):
    src = _delivery(p)
    replies = src._opener.responses
    for url in list(replies):
        if "/eod/SPY?" in url:
            rows = json.loads(replies[url])
            for row in rows:
                if only_last:
                    if row["date"] == CUTOFF.isoformat():
                        row.pop("adjusted_close", None)
                elif row["date"] <= CUTOFF.isoformat():
                    row.pop("adjusted_close", None)
            replies[url] = json.dumps(rows).encode()
    return EodhdSource(FakeOpener(replies))


def test_missing_all_adjusted_closes_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _drop_adj(p)
    rc, out, err = _bars(src)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


def test_missing_last_adjusted_close_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _drop_adj(p, only_last=True)
    rc, out, err = _bars(src)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


@pytest.mark.parametrize("field", ["recordDate", "paymentDate"])
def test_undated_split_with_a_training_dated_field_stops(tmp_path, monkeypatch, field):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    replies = src._opener.responses
    row = {"date": None, "split": "2/1", field: "2008-01-15"}
    for url in list(replies):
        if "/splits/SPY?" in url:
            replies[url] = json.dumps([row]).encode()
    rc, out, err = _bars(EodhdSource(FakeOpener(replies)))
    assert rc == 64, (rc, out, err)


def test_negative_adjusted_references_stop(tmp_path, monkeypatch):
    class NegativeAdjusted(_SyntheticSource):
        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "IEF":
                return bars
            return tuple(replace(b, vendor_adj_close=-b.close) if b.close is not None else b
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = NegativeAdjusted(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


APPROVED = "base-trend-001.toml"


def test_check6_requires_finite_positive_event_references():
    from trada.data.bars import regular_bar, History
    from trada.data.events import Dividend
    from trada.data.quality import run_quality_checks
    p = load_registration(REPO / "prereg" / APPROVED)
    days = CAL.sessions_between(date(2006, 1, 3), date(2006, 1, 10))[:4]
    div = D(1)
    ex = days[2]
    # The local forward adjusted close is 100, 100, 101, 101. The vendor references match
    # it, except the event date and the session before are both negative: their ratio is
    # positive and matches, so 62f873b passes check 6 (SME 5).
    vadj = [D(100), D(-100), D(-101), D(101)]
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100), D(1000), v)
                 for d, v in zip(days, vadj))
    dividend = Dividend("AAA", ex, div, date(2006, 1, 20),
                        announced_on=days[0], evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   dividends={"AAA": (dividend,)})
    rep = run_quality_checks(hist, p.quality, required_start=days[0], required_end=days[-1],
                             required_symbols=("AAA",))
    assert any(i.check == 6 for i in rep.issues), [i.detail for i in rep.issues]


class _UndatedCashDividend(_SyntheticSource):
    """SPY pays one 0.08 USD cash dividend with a pay date and no declaration date. The
    vendor adjusted close carries the distribution, so the adjustment checks agree."""

    ex = date(2006, 3, 15)

    def fetch_events(self, symbol, start, end):
        if symbol != "SPY":
            return (), ()
        return (Dividend(symbol, self.ex, D("0.08"), date(2006, 3, 30)),), ()

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        factor = 1 + D("0.08") / next(b.close for b in bars if b.day == self.ex)
        return tuple(replace(b, vendor_adj_close=(b.close * factor).quantize(D("0.000001")))
                     if b.day >= self.ex else replace(b, vendor_adj_close=b.close)
                     for b in bars)


def test_statement_matches_the_code_for_an_undated_cash_dividend(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _UndatedCashDividend(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)  # an undated cash distribution does not stop the snapshot
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    assert report["unknown_distribution_count"] == 1
    assert not any(i["check"] == 11 for i in report["visible_issues"])
    statement = report["source_facts"]["V20"]["registered_statement"]
    # A split with no known notice stops the snapshot (check 11).
    assert "split with no known notice stops the snapshot" in statement
    assert "check 11" in statement
    # An undated cash distribution posts at the ex-date close and is recorded as unknown.
    assert "undated cash distribution" in statement
    assert "ex-date close" in statement
    assert "unknown distribution" in statement
    # The old blanket wording (any visible event stops the snapshot) is gone.
    assert "visible event" not in statement


def test_split_with_no_known_notice_stops_the_snapshot(tmp_path, monkeypatch):
    from tests.support.fetch_env import _SplitSource
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=None)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)  # a split with no known notice stops the snapshot
