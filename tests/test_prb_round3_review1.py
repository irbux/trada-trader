"""PR B review round 1 findings that remain in the kept parts (addendum 2026-12-10).

Kept: SHV coverage, the adapter refusals, the ledger one-terminal rule, the dated field
evidence, the split-notice check (check 11) with the calendar close, the bounded period
adjustment check, the reviewed build update, and staged publication recovery. Added:
a malformed evidence file fails cleanly (review 3), later rows stay unread (items 11,15),
and unsupported visible actions stop the check (item 15). The data-changing corrections,
terminations, revision comparison and sealed receipts are removed by the addendum.
"""

from __future__ import annotations

import json
from datetime import date, datetime, time, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.clock import FixedClock
from trada.data.bars import History, regular_bar
from trada.data.events import Dividend, Split, Termination
from trada.data.quality import run_quality_checks
from trada.prereg import load_registration
from trada.research.ledger import Ledger
from tests.support.backtest import calendar
from tests.test_review_round5_research import (
    _passing_fetch_env, _field_evidence, _fetch_env, _SyntheticSource, NOW)
from tests.test_research_cli import PREREG

CAL = calendar()


# --- SHV reference coverage from its inception (R-6) --------------------------------

class _NoShvSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        if symbol == self.risk_free:
            return ()
        return super().fetch_bars(symbol, start, end)


def test_missing_shv_coverage_fails_acceptance(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _NoShvSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


class _ShvGapSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol == self.risk_free:
            bars = tuple(b for b in bars if b.day != date(2008, 1, 10))
        return bars


def test_interior_shv_gap_before_cutoff_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _ShvGapSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


# --- adapter refusals (review 11 / SME 13) ------------------------------------------

def test_adapter_refuses_an_unclosed_session():
    from trada_fetch.source import EodhdSource, FakeOpener, SourceError
    rt = datetime(2005, 1, 3, 15, 0, tzinfo=timezone.utc)
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-03&fmt=json"
    row = {"date": "2005-01-03", "open": "100", "high": "101", "low": "99", "close": "100", "volume": "1000"}
    opener = FakeOpener({url: json.dumps([row]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener, retrieval_time=rt).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))


def test_adapter_refuses_an_absent_dividend_currency():
    from trada_fetch.source import EodhdSource, FakeOpener, SourceError
    div = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    spl = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    rows = [{"date": "2005-01-05", "unadjustedValue": "1.00", "paymentDate": "2005-01-10"}]
    opener = FakeOpener({div: json.dumps(rows).encode(), spl: json.dumps([]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 10))


def test_adapter_refuses_a_saturday_dividend_ex_date():
    from trada_fetch.source import EodhdSource, FakeOpener, SourceError
    div = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    spl = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    rows = [{"date": "2005-01-08", "unadjustedValue": "1.00", "currency": "USD"}]
    opener = FakeOpener({div: json.dumps(rows).encode(), spl: json.dumps([]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 10))


def test_adapter_keeps_a_later_malformed_row_unread():
    # items 11, 15: a later-session row is kept raw; it never raises and never prints.
    from trada_fetch.source import EodhdSource, FakeOpener
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2011-03-01&fmt=json"
    rows = [{"date": "2005-01-03", "open": "100", "high": "101", "low": "99", "close": "100", "volume": "1000"},
            {"date": "2011-03-01", "open": "", "high": "", "low": "", "close": "", "volume": ""}]
    opener = FakeOpener({url: json.dumps(rows).encode()})
    src = EodhdSource(opener)
    bars = src.fetch_bars("AAA", date(2005, 1, 3), date(2011, 3, 1))
    assert len(bars) == 1
    assert src.later["AAA"]["bars"][0]["date"] == "2011-03-01"


# --- ledger: exactly one terminal record per attempt (review 14) --------------------

def test_ledger_refuses_two_failures_for_one_start(tmp_path):
    from trada.research.ledger import init_ledger
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha")
    ledger = Ledger(tmp_path, clock)
    start = ledger.append("run_started", {"variant": 1, "identity": {}})
    ledger.append("run_failed", {"sequence": start["seq"], "reason": "x"})
    ledger.append("run_failed", {"sequence": start["seq"], "reason": "y"})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok and "more than one run_failed" in detail


def test_ledger_refuses_two_completions_for_one_start(tmp_path):
    from trada.research.ledger import init_ledger
    from trada.canonical import hash_canonical, canonical_dumps
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha")
    ledger = Ledger(tmp_path, clock)
    start = ledger.append("run_started", {"variant": 1, "identity": {}})
    reports = tmp_path / "reports" / str(start["seq"])
    reports.mkdir(parents=True)
    report = {"result": 1}
    (reports / "report.json").write_text(canonical_dumps(report), encoding="utf-8")
    digest = hash_canonical(report)
    ledger.append("run_completed", {"sequence": start["seq"], "report_digest": digest})
    ledger.append("run_completed", {"sequence": start["seq"], "report_digest": digest})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok and "more than one run_completed" in detail


# --- field evidence: verified date, quoted passage, documented close form -----------

def _verify(evidence, p, research):
    from trada_fetch.field_evidence import verify_field_evidence
    return verify_field_evidence(evidence, p.field_definitions, fee_sha256=p.fees.document_sha256,
                                 fee_address=p.raw["fees"]["schedule"],
                                 history_start=p.history_start.isoformat(),
                                 history_end=p.history_end.isoformat(),
                                 acceptance_dir=research / "acceptance")


def test_field_evidence_refuses_a_pending_retrieval_date(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import FieldEvidenceError
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    evidence["fields"]["close"]["retrieved_on"] = "date pending"
    with pytest.raises(FieldEvidenceError):
        _verify(evidence, p, research)


def test_field_evidence_refuses_a_quotation_absent_from_the_copy(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import FieldEvidenceError
    import hashlib
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    copy = research / "acceptance" / evidence["fields"]["close"]["copy"]
    body = b"an unrelated document with no definition"
    copy.write_bytes(body)
    evidence["fields"]["close"]["sha256"] = hashlib.sha256(body).hexdigest()
    with pytest.raises(FieldEvidenceError):
        _verify(evidence, p, research)


def test_field_evidence_refuses_an_undocumented_close_form(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import FieldEvidenceError
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    evidence["close_form"] = "with_extended_hours_trades"
    with pytest.raises(FieldEvidenceError):
        _verify(evidence, p, research)


def test_malformed_field_evidence_fails_cleanly(tmp_path, monkeypatch, capsys):
    # review 3: a JSON array (not a mapping) must refuse with exit 64, not crash with 1.
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    ev = research / "field-evidence.json"
    ev.write_text(json.dumps(["not", "a", "mapping"]), encoding="utf-8")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(ev))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert "refused" in capsys.readouterr().out


# --- a price-consistent split source (the adjustment check must agree) --------------

EX = date(2006, 6, 1)


class _SplitSource(_SyntheticSource):
    def __init__(self, prereg, *, announced=date(2006, 5, 1), symbols=("SPY",)):
        super().__init__(prereg)
        self.split = Split("SPY", EX, D(1), D(4), announced_on=announced,
                           evidence_kind="date_only" if announced else None)
        self.split_symbols = symbols

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol not in self.split_symbols:
            return bars
        inv = D(1) / self.split.factor
        out = []
        for b in bars:
            if b.day >= EX and b.close is not None:
                out.append(regular_bar(b.day, b.open * inv, b.high * inv, b.low * inv,
                                       b.close * inv, b.volume, b.vendor_adj_close))
            else:
                out.append(b)
        return tuple(out)

    def fetch_events(self, symbol, start, end):
        if symbol in self.split_symbols and start <= EX <= end:
            return (), (self.split,)
        return (), ()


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


# --- check 11 uses the actual exchange close, early closes included (SME 9) ---------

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


# --- unsupported visible actions stop the check (item 15) ---------------------------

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


# --- the bounded train-1 period adjustment check (R-5) ------------------------------

class _CutoffAdjSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        out = []
        for b in bars:
            if b.day == date(2011, 2, 1) and b.vendor_adj_close is not None:
                out.append(regular_bar(b.day, b.open, b.high, b.low, b.close, b.volume,
                                       b.vendor_adj_close * D("1.01")))
            else:
                out.append(b)
        return tuple(out)


def test_cutoff_adjustment_change_fails_the_bounded_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _CutoffAdjSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


# --- staged publication: an existing target folder is refused -----------------------

def test_staged_snapshot_refuses_an_orphan_directory(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    orphan = research / "snapshots" / "vintage-1"
    orphan.mkdir(parents=True)
    f = orphan / "partial.txt"
    f.write_text("interrupted")
    f.chmod(0o444)
    before_stat = f.lstat()
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    out = capsys.readouterr().out
    assert "docs/price-cache.md" in out
    assert "--recover-unfinished" not in out
    assert "1" not in out
    assert f.read_text() == "interrupted"
    after_stat = f.lstat()
    assert after_stat.st_ino == before_stat.st_ino
    assert after_stat.st_mode == before_stat.st_mode
    assert not (orphan / "manifest.json").exists()
    accepted = [r for r in Ledger(research, FixedClock(NOW)).records() if r["type"] == "vintage_accepted"]
    assert accepted == []


# --- A.10: the build file supports a later reviewed authorization -------------------

def test_build_file_supports_a_reviewed_update(tmp_path):
    from trada.prereg import load_build
    f = tmp_path / "build.toml"
    f.write_text(
        'schema = "trada/prereg-build/1"\nregistration = "base-trend-001"\n'
        '[[entry]]\ncode_commit = "aaa"\nsource_tree_digest = "sha256:1"\nsettings_digest = "sha256:2"\n'
        'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-08"\n'
        '[[entry]]\ncode_commit = "bbb"\nsource_tree_digest = "sha256:3"\nsettings_digest = "sha256:4"\n'
        'review_references = ["qa2"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-09"\n')
    assert load_build(f).code_commit == "bbb"