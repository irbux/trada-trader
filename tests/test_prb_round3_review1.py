"""PR B review round 1 (at aacaf6b): the acceptance pipeline, adapter, revision,
ledger and publication fixes. Each test fails on aacaf6b and passes after the fix.

Covers: R-3 recorded pass / failed recheck, R-5 bounded period checks, R-6 SHV
coverage, R-7 split notice (check 11), R-10 documented termination, R-4 symbol-keyed
corrections and kind-specific clearing, the adapter (unclosed session, USD currency,
Saturday ex-date), revision multiplicities, staged snapshot retry, the ledger
one-terminal rule, and the dated field evidence.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.clock import FixedClock
from trada.data.bars import regular_bar
from trada.data.cache import event_content_digest, events_to_rows
from trada.data.events import Dividend, Split, Termination
from trada.research.ledger import Ledger
from tests.support.backtest import calendar
from tests.test_review_round5_research import (
    _passing_fetch_env, _field_evidence, _fetch_env, _SyntheticSource, NOW)

CAL = calendar()


# --- R-3: a failed recheck invalidates the recorded pass ----------------------------

def test_r3_failed_recheck_blocks_the_stale_snapshot(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    capsys.readouterr()
    # The evidence becomes unavailable: the recheck fails and records a non-pass.
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(research / "missing-evidence.json"))
    assert trada_fetch.main("check", source_obj=src) == 64
    # The stale passing report file still exists, but the newest receipt is a fail.
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_r3_snapshot_requires_a_recorded_pass_not_just_a_file(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    # A self-written passing report with no ledger receipt is not an acceptance.
    from trada.canonical import canonical_dumps, hash_canonical
    from trada.data.cache import PinnedReader, read_current
    import os
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    gen_id = read_current(cache, "eodhd")
    reader = PinnedReader(cache, "eodhd", gen_id)
    report = {"schema": "trada/acceptance/1", "field_definitions_ok": True, "visible_issues": [],
              "visible_count": 0, "later_sessions": "sealed", "sealed_digest": hash_canonical([]),
              "generation_id": gen_id, "generation_digest": reader.manifest["generation_digest"],
              "passing": True}
    acc = research / "acceptance" / "current"
    acc.mkdir(parents=True, exist_ok=True)
    (acc / "report.json").write_text(canonical_dumps(report), encoding="utf-8")
    assert trada_fetch.main("snapshot", source_obj=src) == 64


# --- R-6: SHV reference coverage from its inception ---------------------------------

class _NoShvSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        if symbol == self.risk_free:
            return ()
        return super().fetch_bars(symbol, start, end)


def test_r6_missing_shv_coverage_fails_acceptance(tmp_path, monkeypatch, capsys):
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


def test_r6_interior_shv_gap_before_cutoff_fails(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _ShvGapSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


# --- adapter: unclosed session, USD currency, Saturday ex-date ----------------------

def test_adapter_refuses_an_unclosed_session():
    from trada_fetch.source import EodhdSource, FakeOpener, SourceError
    # The retrieval time is before the close of the returned session.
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
    # 2005-01-08 is a Saturday.
    rows = [{"date": "2005-01-08", "unadjustedValue": "1.00", "currency": "USD"}]
    opener = FakeOpener({div: json.dumps(rows).encode(), spl: json.dumps([]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 10))


# --- revision multiplicities --------------------------------------------------------

class _TwoDivSource:
    name = "eodhd"
    data_host = "eodhd.com"

    def __init__(self, first_amount):
        self.first_amount = first_amount

    def fetch_bars(self, symbol, start, end):
        return tuple(regular_bar(d, D(100), D(101), D(99), D(100), D(1000), D(100))
                     for d in CAL.sessions_between(start, end))

    def fetch_events(self, symbol, start, end):
        if symbol != "SPY":
            return (), ()
        day = date(2005, 1, 5)
        divs = (Dividend("SPY", day, self.first_amount, pay_date=date(2005, 1, 10),
                         announced_on=date(2005, 1, 3), evidence_kind="date_only"),
                Dividend("SPY", day, D("0.20"), pay_date=date(2005, 1, 10),
                         announced_on=date(2005, 1, 3), evidence_kind="date_only"))
        return divs, ()


def test_revision_detects_a_changed_first_of_two_same_day_distributions(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    start, end = date(2005, 1, 3), date(2005, 1, 10)
    assert trada_fetch.main("bars", source_obj=_TwoDivSource(D("0.50")), start=start, end=end) == 0
    assert trada_fetch.main("bars", source_obj=_TwoDivSource(D("0.40")), start=start, end=end) == 0
    capsys.readouterr()
    rec = [r for r in Ledger(research, FixedClock(NOW)).records() if r["type"] == "fetch"][-1]
    diffs = rec["data"]["visible_differences"]
    assert any(d["date"] == "2005-01-05" and d.get("kind") == "dividend" for d in diffs)


# --- ledger: exactly one terminal record per attempt --------------------------------

def test_ledger_refuses_two_failures_for_one_start(tmp_path):
    from trada.research.ledger import init_ledger
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha")
    ledger = Ledger(tmp_path, clock)
    start = ledger.append("run_started", {"variant": 1, "identity": {}})
    ledger.append("run_failed", {"sequence": start["seq"], "reason": "x"})
    ledger.append("run_failed", {"sequence": start["seq"], "reason": "y"})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok
    assert "more than one run_failed" in detail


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
    assert not ok
    assert "more than one run_completed" in detail


# --- field evidence: verified date, quoted passage, documented close form -----------

def test_field_evidence_refuses_a_pending_retrieval_date(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import verify_field_evidence, FieldEvidenceError
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    evidence["fields"]["close"]["retrieved_on"] = "date pending"
    with pytest.raises(FieldEvidenceError):
        verify_field_evidence(evidence, p.field_definitions, fee_sha256=p.fees.document_sha256,
                              fee_address=p.raw["fees"]["schedule"],
                              history_start=p.history_start.isoformat(),
                              history_end=p.history_end.isoformat(),
                              acceptance_dir=research / "acceptance")


def test_field_evidence_refuses_a_quotation_absent_from_the_copy(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import verify_field_evidence, FieldEvidenceError
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    # The saved copy does not contain the quoted definition.
    copy = research / "acceptance" / evidence["fields"]["close"]["copy"]
    import hashlib
    body = b"an unrelated document with no definition"
    copy.write_bytes(body)
    evidence["fields"]["close"]["sha256"] = hashlib.sha256(body).hexdigest()
    with pytest.raises(FieldEvidenceError):
        verify_field_evidence(evidence, p.field_definitions, fee_sha256=p.fees.document_sha256,
                              fee_address=p.raw["fees"]["schedule"],
                              history_start=p.history_start.isoformat(),
                              history_end=p.history_end.isoformat(),
                              acceptance_dir=research / "acceptance")


def test_field_evidence_refuses_an_undocumented_close_form(tmp_path, monkeypatch):
    from trada_fetch.field_evidence import verify_field_evidence, FieldEvidenceError
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    evidence = json.loads(_field_evidence(research, p).read_text())
    evidence["close_form"] = "with_extended_hours_trades"
    with pytest.raises(FieldEvidenceError):
        verify_field_evidence(evidence, p.field_definitions, fee_sha256=p.fees.document_sha256,
                              fee_address=p.raw["fees"]["schedule"],
                              history_start=p.history_start.isoformat(),
                              history_end=p.history_end.isoformat(),
                              acceptance_dir=research / "acceptance")

# --- a price-consistent split source (the adjustment check must agree) --------------

EX = date(2006, 6, 1)


class _SplitSource(_SyntheticSource):
    """Adds one split to SPY with as-traded prices scaled so the vendor adjusted
    series agrees with our event handling. ``announced`` controls the notice."""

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


# --- R-7: a visible split without a known notice fails check 11 ---------------------

def test_r7_undocumented_visible_split_fails_the_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=None)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_r7_documented_visible_split_passes_the_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=date(2006, 5, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 0


# --- R-5: the bounded train-1 period adjustment check -------------------------------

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


def test_r5_cutoff_adjustment_change_fails_the_bounded_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _CutoffAdjSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    # The 2011 partial-year and full-window periods end at the cutoff and catch it.
    assert trada_fetch.main("check", source_obj=src) == 64


# --- R-4: a documented halt never clears a missing payment date ---------------------

def test_r4_halt_does_not_clear_a_missing_payment_date():
    from trada.canonical import hash_canonical
    from trada.data.quality import QualityIssue, QualityReport, Resolution
    day = date(2006, 6, 1)
    digest = hash_canonical({"check": 5, "symbol": "SPY", "day": day.isoformat(),
                             "detail": "dividend needs a pay date", "inputs": None})
    issue = QualityIssue(5, "SPY", day, "dividend needs a pay date", False, digest)
    report = QualityReport((issue,))
    res = Resolution("document_halt", digest, "https://issuer.example 2026-12-08 sha256:" + "0" * 64,
                     "qa", "sha256:x", author="irbux")
    assert any(i.record_digest == digest for i in report.unresolved((res,)))


# --- R-4: a correction binds to one symbol, not identical rows of another -----------

def _issuer_copy(research, body=b"issuer notice 2006-05-15"):
    import hashlib
    sha = hashlib.sha256(body).hexdigest()
    acc = research / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    (acc / f"{sha}.txt").write_bytes(body)
    return sha


def test_r4_correction_changes_only_the_named_symbol(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    from trada.prereg import load_registration
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    src = _SplitSource(p, announced=date(2006, 5, 1), symbols=("SPY", "IEF"))
    vendor_row = events_to_rows((), (src.split,), ())[0]
    replacement = dict(vendor_row)
    replacement["announced_on"] = "2006-05-15"
    sha = _issuer_copy(research)
    from trada.data.cache import event_record_identity
    rd = event_record_identity("SPY", vendor_row)
    repd = event_content_digest([replacement])
    lines = ['\n[[entry]]', 'kind = "correct_fact"', f'record_digest = "{rd}"',
             f'independent_source = "https://issuer.example 2026-12-08 sha256:{sha}"',
             'reviewer = "qa"', f'replacement_digest = "{repd}"', 'author = "irbux"',
             '[entry.replacement]']
    for k, v in replacement.items():
        lines.append(f'{k} = "{v}"')
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text() + "\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    import csv
    snap = research / "snapshots" / "vintage-1" / "events"
    with (snap / "SPY.csv").open(newline="") as h:
        spy = list(csv.DictReader(h))
    with (snap / "IEF.csv").open(newline="") as h:
        ief = list(csv.DictReader(h))
    assert spy[0]["announced_on"] == "2006-05-15"
    assert ief[0]["announced_on"] == "2006-05-01"  # the identical IEF row is untouched


# --- R-10: a documented termination enters through a resolution ---------------------

class _TerminatedSource(_SyntheticSource):
    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol == "SPY":
            bars = tuple(b for b in bars if b.day <= date(2011, 1, 28))
        return bars


def test_r10_documented_termination_completes_acceptance(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    from trada.prereg import load_registration
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    src = _TerminatedSource(p)
    sha = _issuer_copy(research, b"issuer liquidation notice 2011-01-28 rate 25.00")
    rd = "sha256:" + "1" * 64
    lines = ['\n[[entry]]', 'kind = "document_termination"', f'record_digest = "{rd}"',
             f'independent_source = "https://issuer.example 2026-12-08 sha256:{sha}"',
             'reviewer = "qa"', 'replacement_digest = "sha256:' + "2" * 64 + '"',
             'author = "irbux"', '[entry.replacement]', 'symbol = "SPY"',
             'kind = "termination"', 'ex_date = "2011-01-28"', 'amount = "25.00"']
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text() + "\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    import csv
    with (research / "snapshots" / "vintage-1" / "events" / "SPY.csv").open(newline="") as h:
        rows = list(csv.DictReader(h))
    terms = [r for r in rows if r["kind"] == "termination"]
    assert terms and terms[0]["ex_date"] == "2011-01-28" and terms[0]["amount"] == "25.00"


# --- staged publication: an interrupted snapshot can be retried ---------------------

def test_staged_snapshot_recovers_an_orphan_directory(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    capsys.readouterr()
    # An interrupted publication left a read-only vintage-1 directory with no receipt.
    orphan = research / "snapshots" / "vintage-1"
    orphan.mkdir(parents=True)
    f = orphan / "partial.txt"
    f.write_text("interrupted")
    f.chmod(0o444)
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    assert (orphan / "manifest.json").is_file()
    accepted = [r for r in Ledger(research, FixedClock(NOW)).records() if r["type"] == "vintage_accepted"]
    assert accepted and accepted[-1]["data"]["number"] == 1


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
    assert load_build(f).code_commit == "bbb"  # the newest reviewed authorization


# --- SME 10: a later-session source data error is sealed, not printed ---------------

def test_adapter_seals_a_later_session_data_error():
    from trada_fetch.source import EodhdSource, FakeOpener
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2011-03-01&fmt=json"
    rows = [{"date": "2005-01-03", "open": "100", "high": "101", "low": "99", "close": "100", "volume": "1000"},
            {"date": "2011-03-01", "open": "", "high": "", "low": "", "close": "", "volume": ""}]
    opener = FakeOpener({url: json.dumps(rows).encode()})
    src = EodhdSource(opener, seal_after=date(2011, 2, 1))
    bars = src.fetch_bars("AAA", date(2005, 1, 3), date(2011, 3, 1))
    assert len(bars) == 1  # the clean train-1 prefix completes
    assert src.sealed and src.sealed[0]["date"] == "2011-03-01"
