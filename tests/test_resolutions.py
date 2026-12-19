"""Resolutions of quality findings: confirmations, supplied notices and corrected facts."""

import csv
import json
import os
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.data.cache import event_content_digest, event_record_identity, events_to_rows
from trada.data.events import Dividend
from trada.prereg import load_resolutions

from tests.support.fetch_env import (
    _append,
    _authorize,
    _bars,
    _CentCorrectSource,
    _completed_digest,
    _confirmation_toml,
    _correct_toml,
    _corrected_digest,
    _env,
    _good_supply,
    _guarded,
    _issuer_copy,
    _passing_fetch_env,
    _setup_correct,
    _setup_flag,
    _setup_split,
    _snapshot,
    _supply_toml,
    _SyntheticSource,
    _two_copies,
    CORRECT_DAY,
    EX,
    NOTICE,
    REPO,
)


SPIKE_DAY = date(2006, 1, 10)


def test_confirmation_clears_the_flag_and_changes_no_data(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    # The confirmation changes no price: the flagged bar keeps its reported close.
    with (research / "snapshots" / "vintage-1" / "bars" / "SPY.csv").open(newline="") as h:
        rows = {r["date"]: r for r in csv.DictReader(h)}
    assert D(rows[SPIKE_DAY.isoformat()]["close"]) == close


@pytest.mark.parametrize("bad", ["record", "replacement", "vendor", "author", "missing_copy", "no_address"])
def test_invalid_confirmation_leaves_the_flag_blocking(tmp_path, monkeypatch, capsys, bad):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good = f"https://issuer.example/notice 2026-12-08 sha256:{sha}"
    if bad == "record":
        text = _confirmation_toml("sha256:wrong", repd, independent_source=good)
    elif bad == "replacement":
        text = _confirmation_toml(rd, "sha256:wrong", independent_source=good)
    elif bad == "vendor":
        text = _confirmation_toml(rd, repd, independent_source="vendor")
    elif bad == "no_address":
        text = _confirmation_toml(rd, repd, independent_source=f"2026-12-08 sha256:{sha}")
    elif bad == "missing_copy":
        text = _confirmation_toml(rd, repd, independent_source=f"https://issuer.example 2026-12-08 sha256:{'f' * 64}")
    else:  # author == reviewer
        text = _confirmation_toml(rd, repd, independent_source=good, reviewer="irbux", author="irbux")
    _append(repo, text)
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_other_resolution_kind_stops_the_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}",
                                     kind="correct_fact"))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_supply_notice_clears_check11_and_stores_the_completed_row(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    _good_supply(repo, research, issue, split)
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    with (snap / "events" / "SPY.csv").open(newline="") as h:
        srow = next(r for r in csv.DictReader(h) if r["kind"] == "split")
    # Only the notice fields change; ex-date and ratio stay as delivered.
    assert srow["announced_on"] == NOTICE.isoformat()
    assert srow["announcement_evidence_kind"] == "date_only"
    assert srow["ex_date"] == EX.isoformat()
    assert srow["split_new"] == "1" and srow["split_old"] == "4"
    report = json.loads((snap / "report.json").read_text())
    assert any(s["record_digest"] == issue.record_digest for s in report["supplies"])
    assert not any(i["check"] == 11 for i in report["visible_issues"])


@pytest.mark.parametrize("bad", ["notice_on_ex", "notice_after_ex", "vendor_url", "fee_url",
                                 "absent_quotation", "wrong_replacement", "wrong_record",
                                 "dividend_notice", "changed_ratio", "reviewer_is_author"])
def test_invalid_supply_is_refused(tmp_path, monkeypatch, capsys, bad):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    if bad == "notice_on_ex":
        _good_supply(repo, research, issue, split, announced_on=EX)
    elif bad == "notice_after_ex":
        _good_supply(repo, research, issue, split, announced_on=date(2006, 6, 2))
    elif bad == "vendor_url":
        _good_supply(repo, research, issue, split, source_url="https://eodhd.com/notice")
    elif bad == "fee_url":
        _good_supply(repo, research, issue, split, source_url="https://files.alpaca.markets/notice")
    elif bad == "absent_quotation":
        _good_supply(repo, research, issue, split, quoted="a passage not in the saved copy")
    elif bad == "wrong_replacement":
        _good_supply(repo, research, issue, split, replacement_digest="sha256:" + "0" * 64)
    elif bad == "wrong_record":
        _good_supply(repo, research, issue, split, record_digest="sha256:" + "1" * 64)
    elif bad == "dividend_notice":
        div = Dividend("SPY", EX, D("0.08"), pay_date=date(2006, 6, 15))
        div_digest = event_record_identity("SPY", events_to_rows((div,), (), ())[0])
        _good_supply(repo, research, issue, split, record_digest=div_digest)
    elif bad == "changed_ratio":
        bad_repd = _completed_digest(split, new=D(2))  # a changed ratio, not the completed row
        _good_supply(repo, research, issue, split, replacement_digest=bad_repd)
    else:  # reviewer == author
        _good_supply(repo, research, issue, split, reviewer="irbux", author="irbux")
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_supply_notice_on_decision_session_date_only_still_blocks(tmp_path, monkeypatch, capsys):
    # A notice on the decision session with a date only is before the ex-date but not
    # known before the open (A.8). The supply fills the row; check 11 still blocks.
    from tests.support.backtest import calendar
    cal = calendar()
    d = cal.session_before(EX)
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    _good_supply(repo, research, issue, split, announced_on=d)
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_supply_notice_timed_before_close_on_decision_session_passes(tmp_path, monkeypatch, capsys):
    from datetime import time
    from tests.support.backtest import calendar
    cal = calendar()
    d = cal.session_before(EX)
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    _good_supply(repo, research, issue, split, announced_on=d, kind="date_time",
                 notice_time=time(15, 0).isoformat())
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_engine_uses_the_supplied_notice_via_the_snapshot(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    _good_supply(repo, research, issue, split)
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 0, (code, o, e)
    assert books  # the engine ran: the supplied notice made the split known (A.8)


def test_other_resolution_kinds_still_stop_the_check(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    sha = _issuer_copy(research, b"issuer announces the split on 2006-05-01")
    for kind in ("correct_fact", "document_halt", "document_termination"):
        _append(repo, _supply_toml(issue.record_digest, _completed_digest(split),
                                   announced_on=NOTICE.isoformat(),
                                   independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}",
                                   quoted="issuer announces the split", entry_kind=kind))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64


def test_refusal_prints_digests_for_a_split_notice_issue(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    out = capsys.readouterr().out
    assert issue.record_digest in out
    unchanged = event_content_digest([issue.inputs["event"]])
    assert unchanged in out
    assert "split not known" not in out  # the detail text (no price/return) is not printed


def test_refusal_prints_digests_for_a_large_move_flag(tmp_path, monkeypatch, capsys):
    from trada.data.cache import bar_to_row, bar_content_digest
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2006, 1, 10))
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    out = capsys.readouterr().out
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, prereg_dir, cache, research)
    flag = next(i for i in res["blocking"] if i.check == 3)
    assert flag.record_digest in out
    bar = res["history"].bar_on(flag.symbol, flag.day)
    assert bar_content_digest([bar_to_row(bar)]) in out
    assert "close-to-close change" not in out  # no return is printed


def test_correct_fact_clears_the_flag_and_stores_the_corrected_bar(tmp_path, monkeypatch, capsys):
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch)
    sha1, sha2 = _two_copies(research, "111.50")
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D("111.50")),
                                corrected_close="111.50", sha1=sha1, sha2=sha2))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    with (snap / "bars" / "SPY.csv").open(newline="") as h:
        row = next(r for r in csv.DictReader(h) if r["date"] == CORRECT_DAY.isoformat())
    assert D(row["close"]) == D("111.50")
    # No other field changes.
    assert D(row["open"]) == D(200) and D(row["high"]) == D(205) and D(row["low"]) == D(95)
    report = json.loads((snap / "report.json").read_text())
    corr = next(c for c in report["corrections"] if c["record_digest"] == flag.record_digest)
    assert corr["old_close"] == "200" and corr["new_close"] == "111.50"
    assert len(corr["sources"]) == 2
    assert corr["sources"][0]["host"] != corr["sources"][1]["host"]


@pytest.mark.parametrize("bad", ["one_source", "same_host", "sources_disagree", "close_outside_range",
                                 "unflagged_bar", "other_field_changed", "vendor_host", "fee_host",
                                 "quotation_absent", "reviewer_is_author"])
def test_invalid_correct_fact_is_refused(tmp_path, monkeypatch, capsys, bad):
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch)
    close = "111.50"
    sha1, sha2 = _two_copies(research, close)
    repd = _corrected_digest(bar, D(close))
    kw = {}
    if bad == "one_source":
        sha2 = ""
        kw = dict(url2="", quoted2="")
    elif bad == "same_host":
        kw = dict(url2="https://issuer-one.example/other")
    elif bad == "sources_disagree":
        kw = dict(quoted2="the close 112.00")
    elif bad == "close_outside_range":
        close = "210"
        sha1, sha2 = _two_copies(research, close)
        repd = _corrected_digest(bar, D(close))
    elif bad == "unflagged_bar":
        kw = dict(record_digest="sha256:" + "0" * 64)
    elif bad == "other_field_changed":
        from trada.data.cache import bar_to_row, bar_content_digest
        repd = bar_content_digest([bar_to_row(replace(bar, close=D(close), open=D(999)))])
    elif bad == "vendor_host":
        kw = dict(url1="https://eodhd.com/notice")
    elif bad == "fee_host":
        kw = dict(url1="https://files.alpaca.markets/notice")
    elif bad == "quotation_absent":
        kw = dict(quoted1="a passage not in the saved copy")
    else:  # reviewer == author
        kw = dict(reviewer="irbux", author="irbux")
    rd = kw.pop("record_digest", flag.record_digest)
    _append(repo, _correct_toml(rd, repd, corrected_close=close, sha1=sha1, sha2=sha2, **kw))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_corrected_bar_counts_as_confirmed_for_check3():
    from trada.data.quality import confirmed_correction_issues, _issue
    flagged = _issue(3, "SPY", CORRECT_DAY, "close-to-close change 0.30 above 0.20", is_flag=True)
    other = _issue(3, "SPY", date(2006, 1, 11), "close-to-close change 0.25 above 0.20", is_flag=True)
    out = confirmed_correction_issues((flagged, other), [("SPY", CORRECT_DAY)])
    assert flagged not in out and other in out


def test_correct_fact_engine_reads_only_the_corrected_snapshot(tmp_path, monkeypatch, capsys):
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch)
    sha1, sha2 = _two_copies(research, "111.50")
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D("111.50")),
                                corrected_close="111.50", sha1=sha1, sha2=sha2))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 0, (code, o, e)
    assert books


@pytest.mark.parametrize("entered", ["23", "23.3"])
def test_correct_fact_prefix_of_the_quoted_close_is_refused(tmp_path, monkeypatch, capsys, entered):
    # Both copies give the full close 23.34. A prefix of it is not the close: read the
    # complete number from each quotation and compare it to the cent (item 20).
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch, source_cls=_CentCorrectSource)
    sha1, sha2 = _two_copies(research, "23.34")
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D(entered)),
                                corrected_close=entered, sha1=sha1, sha2=sha2,
                                quoted1="the close 23.34", quoted2="the close 23.34"))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_correct_fact_sources_disagree_to_the_cent_is_refused(tmp_path, monkeypatch, capsys):
    # The two copies give 111.51 and 111.59. The entered 111.5 is a prefix of both, but
    # neither source gives the entered close to the cent (item 20).
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch)
    sha1 = _issuer_copy(research, b"issuer one reports the close 111.51 on 2006-01-10")
    sha2 = _issuer_copy(research, b"issuer two reports the close 111.59 on 2006-01-10")
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D("111.5")),
                                corrected_close="111.5", sha1=sha1, sha2=sha2,
                                quoted1="the close 111.51", quoted2="the close 111.59"))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_correct_fact_exact_close_in_both_sources_is_accepted(tmp_path, monkeypatch, capsys):
    # The control: both copies give exactly 23.34 and the entry supplies 23.34.
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch, source_cls=_CentCorrectSource)
    sha1, sha2 = _two_copies(research, "23.34")
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D("23.34")),
                                corrected_close="23.34", sha1=sha1, sha2=sha2))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    with (snap / "bars" / "SPY.csv").open(newline="") as h:
        row = next(r for r in csv.DictReader(h) if r["date"] == CORRECT_DAY.isoformat())
    assert D(row["close"]) == D("23.34")


@pytest.mark.parametrize("document", ["no_time", "other_time"])
def test_supply_time_needs_the_document_time(tmp_path, monkeypatch, capsys, document):
    # A date-only document gives date_only and no time. An entered 15:00 is refused
    # unless the saved copy states that time (item 17).
    from datetime import time
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    statement = f"issuer announces the split on {NOTICE.isoformat()}"
    if document == "other_time":
        statement += " at 16:30"
    sha = _issuer_copy(research, statement.encode())
    repd = _completed_digest(split, announced_on=NOTICE, kind="date_time", notice_time=time(15, 0))
    _append(repo, _supply_toml(issue.record_digest, repd, announced_on=NOTICE.isoformat(),
                               kind="date_time", notice_time="15:00:00",
                               independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}",
                               quoted=statement))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


@pytest.mark.parametrize("quotation", ["iso_other_day", "month_name_other_day", "no_date"])
def test_supply_date_must_match_the_quotation(tmp_path, monkeypatch, capsys, quotation):
    # The supplied notice date must equal the date the quotation states (item 17).
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    if quotation == "iso_other_day":
        statement = "issuer announces the split on 2006-05-02"
    elif quotation == "month_name_other_day":
        statement = "issuer announces the split on May 2, 2006"
    else:
        statement = "issuer announces the split"
    sha = _issuer_copy(research, statement.encode())
    _append(repo, _supply_toml(issue.record_digest, _completed_digest(split),
                               announced_on=NOTICE.isoformat(),
                               independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}",
                               quoted=statement))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_supply_notice_date_must_equal_the_quoted_july_11(tmp_path):
    # The archived EEM supplement is dated July 11, 2008. An entered 2008-07-10 notice
    # with a quotation naming July 11 has no evidence for its date (item 17).
    from datetime import time
    from trada.data.bars import History
    from trada.data.events import Split
    from trada.data.quality import Resolution, run_quality_checks, verify_supplied_notices
    from trada_fetch.source_url import validate_source_url
    from tests.support.backtest import base_prereg, calendar
    ex = date(2008, 7, 24)
    split = Split("EEM", ex, D(3), D(1))
    history = History(calendar=calendar(), start=ex, bars={"EEM": ()}, splits={"EEM": (split,)})
    p = base_prereg()
    before = run_quality_checks(history, p.quality, required_start=ex, required_end=ex,
                                notice_check=True)
    flag = next(i for i in before.issues if i.check == 11)
    sha = _issuer_copy(tmp_path, b"Supplement dated July 11, 2008 to the Prospectus")
    completed = replace(split, announced_on=date(2008, 7, 10), evidence_kind="date_time",
                        announced_at=time(15, 0))
    res = Resolution("supply_missing_fact", flag.record_digest,
                     f"https://announcements.asx.example/pdf 2026-12-11 sha256:{sha}",
                     "qa", event_content_digest(events_to_rows((), (completed,), ())), "irbux",
                     source_url="https://announcements.asx.example/pdf",
                     quoted="Supplement dated July 11, 2008",
                     announced_on="2008-07-10", announcement_evidence_kind="date_time",
                     announcement_time="15:00:00")
    verified, errors = verify_supplied_notices([res], before, history, tmp_path / "acceptance",
                                               cutoff=date(2011, 2, 1), vendor_hosts=("eodhd.com",),
                                               fee_sha256=p.fees.document_sha256,
                                               source_url_validator=validate_source_url)
    assert not verified and errors


@pytest.mark.parametrize("kind,notice_time,expected_time",
                         [("date_time", "15:00:00", "15:00:00"), ("date_only", "", "")])
def test_supply_report_entry_carries_evidence_kind_and_time(tmp_path, monkeypatch, capsys,
                                                            kind, notice_time, expected_time):
    # The acceptance report entry names the evidence kind and time so the reviewer can
    # check the cutoff (item 17).
    from tests.support.backtest import calendar
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    if kind == "date_time":
        announced_on = calendar().session_before(EX)  # timed before the close: known
    else:
        announced_on = NOTICE
    _good_supply(repo, research, issue, split, announced_on=announced_on, kind=kind,
                 notice_time=notice_time)
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    report = json.loads((snap / "report.json").read_text())
    entry = next(s for s in report["supplies"] if s["record_digest"] == issue.record_digest)
    assert entry["announcement_evidence_kind"] == kind
    assert entry["announcement_time"] == expected_time


def test_three_fund_equal_split_supplies_apply_to_their_own_fund(tmp_path, monkeypatch, capsys):
    # EEM, EFA and IJR share the same 3-for-1 split terms on 2005-06-09. The event row
    # omits the symbol, so each supply must bind to its own fund's split row (item 17).
    from trada.data.events import Split
    ex = date(2005, 6, 9)
    notice = date(2005, 5, 25)
    funds = ("EEM", "EFA", "IJR")
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)

    class ThreeFundSource(_SyntheticSource):
        def fetch_events(self, symbol, start, end):
            if symbol in funds and start <= ex <= end:
                return (), (Split(symbol, ex, D(3), D(1)),)
            return (), ()

        def fetch_bars(self, symbol, start, end):
            bars = super().fetch_bars(symbol, start, end)
            if symbol not in funds:
                return bars
            return tuple(replace(b, open=b.open * 3, high=b.high * 3, low=b.low * 3,
                                 close=b.close * 3) if b.day < ex else b for b in bars)

    src = ThreeFundSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, prereg_dir, cache, research)
    issues = [i for i in res["report"].issues
              if i.check == 11 and i.detail.startswith("split not known")]
    assert {i.symbol for i in issues} == set(funds)
    assert len({i.record_digest for i in issues}) == 3
    for issue in issues:
        split = res["history"].splits[issue.symbol][0]
        statement = f"issuer announces the {issue.symbol} three-for-one split on {notice.isoformat()}"
        sha = _issuer_copy(research, statement.encode())
        _append(repo, _supply_toml(issue.record_digest, _completed_digest(split, announced_on=notice),
                                   announced_on=notice.isoformat(),
                                   independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}",
                                   quoted=statement))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    snap = research / "snapshots" / "vintage-1"
    report = json.loads((snap / "report.json").read_text())
    assert {s["symbol"] for s in report["supplies"]} == set(funds)
    assert {s["record_digest"] for s in report["supplies"]} == {i.record_digest for i in issues}
    assert not any(i["check"] == 11 for i in report["visible_issues"])
    for symbol in funds:
        with (snap / "events" / f"{symbol}.csv").open(newline="") as h:
            srow = next(r for r in csv.DictReader(h) if r["kind"] == "split")
        assert srow["announced_on"] == notice.isoformat()


@pytest.mark.parametrize("entered", ["20.10", "23.34"])
def test_correct_fact_full_ohlc_row_is_refused(tmp_path, monkeypatch, capsys, entered):
    # A full open-high-low-close row states four numbers. The close must be the only
    # number in the quotation; the daily low must not pass as the close (item 20).
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch, source_cls=_CentCorrectSource)
    row = "open 20.64 high 24.24 low 20.10 close 23.34"
    sha1 = _issuer_copy(research, f"issuer one row: {row}".encode())
    sha2 = _issuer_copy(research, f"issuer two row: {row}".encode())
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D(entered)),
                                corrected_close=entered, sha1=sha1, sha2=sha2,
                                quoted1=row, quoted2=row))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


@pytest.mark.parametrize("quoted,copy_close", [("23", "23.34"), ("23.34", "23.34000015258789")])
def test_correct_fact_quotation_cut_inside_a_price_is_refused(tmp_path, monkeypatch, capsys, quoted, copy_close):
    # The quotation ends inside a longer price in the saved copy. Its single number must
    # not continue in the copy just outside the quotation (item 20).
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch, source_cls=_CentCorrectSource)
    sha1 = _issuer_copy(research, f"issuer one close {copy_close} end".encode())
    sha2 = _issuer_copy(research, f"issuer two close {copy_close} end".encode())
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D(quoted)),
                                corrected_close=quoted, sha1=sha1, sha2=sha2,
                                quoted1=quoted, quoted2=quoted))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_correct_fact_sentence_ending_in_a_price_is_accepted(tmp_path, monkeypatch, capsys):
    # A final sentence period after the close is punctuation, not a longer number. Both
    # sources state exactly one number, the close (item 20).
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch, source_cls=_CentCorrectSource)
    q1, q2 = "The shares closed at $23.34.", "The closing price was $23.34."
    sha1 = _issuer_copy(research, q1.encode())
    sha2 = _issuer_copy(research, q2.encode())
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D("23.34")),
                                corrected_close="23.34", sha1=sha1, sha2=sha2,
                                quoted1=q1, quoted2=q2))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    with (snap / "bars" / "SPY.csv").open(newline="") as h:
        row = next(r for r in csv.DictReader(h) if r["date"] == CORRECT_DAY.isoformat())
    assert D(row["close"]) == D("23.34")


EEM_EX = date(2008, 7, 24)


EEM_HEADING = ("Supplement dated July 11, 2008 to the Prospectus dated January 1, 2008 "
               "for the iShares MSCI Emerging Markets Index Fund")


# The cover letter of the archived EEM supplement: the issuer dates the supplement 11 July
# 2008. A quotation starting at the second digit of the day cuts the date to 1 July 2008.
EEM_SUPPLEMENT_LINE = ("Barclays Global Investors (BGI) has, by a supplement dated "
                       "11 July 2008, updated certain information to the attached US prospectus")


def _eem_split_supply(tmp_path, *, quoted, announced_on, copy=EEM_HEADING):
    from trada.data.bars import History
    from trada.data.events import Split
    from trada.data.quality import Resolution, run_quality_checks, verify_supplied_notices
    from trada_fetch.source_url import validate_source_url
    from tests.support.backtest import base_prereg, calendar
    split = Split("EEM", EEM_EX, D(3), D(1))
    history = History(calendar=calendar(), start=EEM_EX, bars={"EEM": ()}, splits={"EEM": (split,)})
    p = base_prereg()
    before = run_quality_checks(history, p.quality, required_start=EEM_EX, required_end=EEM_EX,
                                notice_check=True)
    flag = next(i for i in before.issues if i.check == 11)
    sha = _issuer_copy(tmp_path, copy.encode())
    completed = replace(split, announced_on=date.fromisoformat(announced_on), evidence_kind="date_only")
    res = Resolution("supply_missing_fact", flag.record_digest,
                     f"https://announcements.asx.example/pdf 2026-12-11 sha256:{sha}", "qa",
                     event_content_digest(events_to_rows((), (completed,), ())), "irbux",
                     source_url="https://announcements.asx.example/pdf", quoted=quoted,
                     announced_on=announced_on, announcement_evidence_kind="date_only")
    return verify_supplied_notices([res], before, history, tmp_path / "acceptance",
                                   cutoff=date(2011, 2, 1), vendor_hosts=("eodhd.com",),
                                   fee_sha256=p.fees.document_sha256,
                                   source_url_validator=validate_source_url)


@pytest.mark.parametrize("announced_on", ["2008-07-11", "2008-01-01"])
def test_supply_two_date_heading_is_refused(tmp_path, announced_on):
    # The archived EEM heading names the supplement (2008-07-11) and the prospectus
    # (2008-01-01). Neither date may pass from a two-date quotation (item 17).
    verified, errors = _eem_split_supply(tmp_path, quoted=EEM_HEADING, announced_on=announced_on)
    assert not verified and errors


def test_supply_single_date_quotation_is_accepted(tmp_path):
    # A quotation stating only the supplement date supplies that notice date (item 17).
    verified, errors = _eem_split_supply(tmp_path, quoted="Supplement dated July 11, 2008",
                                         announced_on="2008-07-11")
    assert len(verified) == 1 and not errors


def test_supply_pm_time_is_1630_and_blocks_the_decision_session(tmp_path):
    # "4:30 PM ET" is 16:30 Eastern, after the 16:00 exchange close. A notice on the
    # decision session at 16:30 is not known before the next open (item 17). The quotation's
    # time is read with its AM/PM marker and its Eastern zone, not as 04:30.
    from datetime import time
    from trada.data.bars import History
    from trada.data.events import Split
    from trada.data.quality import (Resolution, apply_supplies, run_quality_checks,
                                    verify_supplied_notices)
    from trada_fetch.source_url import validate_source_url
    from tests.support.backtest import base_prereg, calendar
    cal = calendar()
    d = cal.session_before(EEM_EX)
    split = Split("EEM", EEM_EX, D(3), D(1))
    history = History(calendar=cal, start=EEM_EX, bars={"EEM": ()}, splits={"EEM": (split,)})
    p = base_prereg()
    before = run_quality_checks(history, p.quality, required_start=EEM_EX, required_end=EEM_EX,
                                notice_check=True)
    flag = next(i for i in before.issues if i.check == 11)
    statement = f"Issuer announces the split on {d.isoformat()} at 4:30 PM ET."
    sha = _issuer_copy(tmp_path, statement.encode())
    completed = replace(split, announced_on=d, evidence_kind="date_time", announced_at=time(16, 30))
    res = Resolution("supply_missing_fact", flag.record_digest,
                     f"https://issuer.example/notice 2026-12-11 sha256:{sha}", "qa",
                     event_content_digest(events_to_rows((), (completed,), ())), "irbux",
                     source_url="https://issuer.example/notice", quoted=statement,
                     announced_on=d.isoformat(), announcement_evidence_kind="date_time",
                     announcement_time="16:30:00")
    verified, errors = verify_supplied_notices([res], before, history, tmp_path / "acceptance",
                                               cutoff=date(2011, 2, 1), vendor_hosts=("eodhd.com",),
                                               fee_sha256=p.fees.document_sha256,
                                               source_url_validator=validate_source_url)
    assert not errors and len(verified) == 1
    assert verified[0][2].announced_at == time(16, 30)  # 4:30 PM is 16:30
    after = apply_supplies(history, verified)
    rerun = run_quality_checks(after, p.quality, required_start=EEM_EX, required_end=EEM_EX,
                               notice_check=True)
    assert any(i.check == 11 for i in rerun.issues)  # 16:30 is not before the 16:00 close


def test_supply_time_outside_the_quotation_is_not_used(tmp_path, monkeypatch, capsys):
    # A date-only quotation with contact hours elsewhere in the copy gives no notice time.
    # The verifier reads a time only from the quotation itself (item 17).
    from datetime import time
    from tests.support.backtest import calendar
    d = calendar().session_before(EX)
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    quote = f"Issuer announces the split on {d.isoformat()}"
    document = quote + ".\nInvestor information line hours: 09:00 to 15:00 ET."
    sha = _issuer_copy(research, document.encode())
    repd = _completed_digest(split, announced_on=d, kind="date_time", notice_time=time(15, 0))
    _append(repo, _supply_toml(issue.record_digest, repd, announced_on=d.isoformat(),
                               kind="date_time", notice_time="15:00:00",
                               independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}",
                               quoted=quote))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


# The archived two-session Yahoo JSON for EEM 2008-10-28. The close array separates the two
# sessions with a comma: "close":[19.299999237060547,23.34000015258789].
EEM_YAHOO_JSON = '{"chart":{"result":[{"meta":{"currency":"USD","symbol":"EEM","exchangeName":"PCX","isCMEFuture":false,"fullExchangeName":"NYSEArca","instrumentType":"ETF","firstTradeDate":1050327000,"regularMarketTime":1797022800,"hasPrePostMarketData":true,"gmtoffset":-18000,"timezone":"EST","exchangeTimezoneName":"America/New_York","regularMarketPrice":57.3,"regularMarketChangePercent":0.526,"fulldayPrice":57.3,"fulldayChange":0.3,"fulldayChangePercent":0.526,"fiftyTwoWeekHigh":71.57,"fiftyTwoWeekLow":52.58,"regularMarketDayHigh":57.545,"regularMarketDayLow":56.8,"regularMarketVolume":31581735,"longName":"iShares MSCI Emerging Markets ETF","shortName":"iShares MSCI Emerging Index Fun","chartPreviousClose":19.82,"priceHint":2,"currentTradingPeriod":{"pre":{"timezone":"EST","start":1796979600,"end":1796999400,"gmtoffset":-18000},"regular":{"timezone":"EST","start":1796999400,"end":1797022800,"gmtoffset":-18000},"post":{"timezone":"EST","start":1797022800,"end":1797037200,"gmtoffset":-18000}},"dataGranularity":"1d","range":"","validRanges":["1d","5d","1mo","3mo","6mo","1y","2y","5y","10y","ytd","max"]},"timestamp":[1225114200,1225200600],"indicators":{"quote":[{"volume":[142877900,219283400],"close":[19.299999237060547,23.34000015258789],"low":[19.15999984741211,20.100000381469727],"open":[19.309999465942383,20.639999389648438],"high":[20.440000534057617,24.239999771118164]}],"adjclose":[{"adjclose":[13.235641479492188,16.00621223449707]}]}}],"error":null}}'


@pytest.mark.parametrize("quoted,announced_on,accepted",
                         [("1 July 2008, updated certain information", "2008-07-01", False),
                          ("11 July 2008, updated certain information", "2008-07-11", True)])
def test_supply_notice_date_must_be_complete_in_the_copy(tmp_path, quoted, announced_on, accepted):
    # The supplement cover letter is dated 11 July 2008. A quotation starting at the second
    # digit of the day cuts the date to 1 July 2008 and must refuse; the complete date
    # supplies 2008-07-11 (item 17).
    verified, errors = _eem_split_supply(tmp_path, quoted=quoted, announced_on=announced_on,
                                         copy=EEM_SUPPLEMENT_LINE)
    if accepted:
        assert len(verified) == 1 and not errors
    else:
        assert not verified and errors


def test_correct_fact_json_array_separator_is_accepted(tmp_path, monkeypatch, capsys):
    # The comma in the archived close array separates two numbers; it is not part of the
    # second number. Quoting the complete 23.34000015258789 with the FT cell as the second
    # source supplies the 23.34 close (item 20).
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch, source_cls=_CentCorrectSource)
    sha1 = _issuer_copy(research, EEM_YAHOO_JSON.encode())
    sha2 = _issuer_copy(research, b"<td>23.34</td>")
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D("23.34")),
                                corrected_close="23.34", sha1=sha1, sha2=sha2,
                                quoted1="23.34000015258789", quoted2="23.34"))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    with (snap / "bars" / "SPY.csv").open(newline="") as h:
        row = next(r for r in csv.DictReader(h) if r["date"] == CORRECT_DAY.isoformat())
    assert D(row["close"]) == D("23.34")


@pytest.mark.parametrize("quoted", ["23.34", "23.3400001525878"])
def test_correct_fact_cut_inside_the_json_price_is_refused(tmp_path, monkeypatch, capsys, quoted):
    # A quotation cut inside the archived price still refuses: the number continues in the
    # copy just outside the quotation (item 20).
    repo, research, src, p, flag, bar = _setup_correct(tmp_path, monkeypatch, source_cls=_CentCorrectSource)
    sha1 = _issuer_copy(research, EEM_YAHOO_JSON.encode())
    sha2 = _issuer_copy(research, b"<td>23.34</td>")
    _append(repo, _correct_toml(flag.record_digest, _corrected_digest(bar, D(quoted)),
                                corrected_close=quoted, sha1=sha1, sha2=sha2,
                                quoted1=quoted, quoted2="23.34"))
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64
    assert not (research / "snapshots" / "vintage-1").exists()


def test_correct_fact_thousands_separator_is_one_number():
    # A thousands comma inside one number is part of it: 1,234.56 is the single number
    # 1234.56. A quotation cut at that comma still refuses (item 20).
    from trada.data.quality import _quotation_states_close
    assert _quotation_states_close("1,234.56", D("1234.56"), "the close 1,234.56 end")
    assert not _quotation_states_close("234.56", D("234.56"), "the close 1,234.56 end")
    assert not _quotation_states_close("1", D("1"), "the close 1,234.56 end")


def test_vendor_host_is_not_an_independent_source(tmp_path, monkeypatch):
    from tests.support.fetch_env import _setup_flag, _issuer_copy, _confirmation_toml, _append
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research, b"Another copy of the vendor daily data; no independent observation.")
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://eodhd.com/api/eod/SPY 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_dividend_confirmation_binds_the_event_row(tmp_path, monkeypatch):
    from trada.data.events import Dividend
    from trada.data.cache import bar_to_row, bar_content_digest, event_content_digest, events_to_rows
    from dataclasses import replace
    from tests.support.fetch_env import _issuer_copy, _confirmation_toml, _append
    ex = date(2006, 3, 15)

    class LargeDividend(_SyntheticSource):
        def __init__(self, p):
            super().__init__(p)
            self.pay = date(2006, 3, 30)
            self.event_amount = D(20)

        def fetch_events(self, s, start, end):
            if s != "SPY":
                return (), ()
            return (Dividend(s, ex, self.event_amount, self.pay,
                             announced_on=date(2006, 3, 1), evidence_kind="date_only"),), ()

        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "SPY":
                return bars
            factor = 1 + self.event_amount / next(b.close for b in bars if b.day == ex)
            return tuple(replace(b, vendor_adj_close=(b.close * factor).quantize(D("0.000001")))
                         if b.day >= ex else replace(b, vendor_adj_close=b.close)
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = LargeDividend(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64  # the large dividend flag blocks before any confirmation
    pd = repo / "prereg"
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, pd, cache, research)
    flags = res["blocking"]
    assert len(flags) == 1, [i.detail for i in flags]
    rd = flags[0].record_digest
    bar = res["history"].bar_on("SPY", ex)
    bar_hash = bar_content_digest([bar_to_row(bar)])
    event_hash = event_content_digest(events_to_rows(*src.fetch_events("SPY", ex, ex), ()))
    assert bar_hash != event_hash
    sha = _issuer_copy(research, b"SPY pays USD 20 per share March 30 on the March 15 2006 ex-date.")
    # The replacement hashes the price bar, not the event row: it must NOT clear the flag.
    _append(repo, _confirmation_toml(rd, bar_hash,
                                     independent_source=f"https://issuer.example/2006-notice 2026-12-08 sha256:{sha}"))
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)
    # Moving the payment date changes the event row; the same confirmation stays blocking.
    src.pay = date(2011, 2, 15)
    new_hash = event_content_digest(events_to_rows(*src.fetch_events("SPY", ex, ex), ()))
    assert new_hash != event_hash
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


def test_inline_replacement_table_is_rejected(tmp_path):
    res = REPO / "prereg" / "base-trend-001.resolutions.toml"
    text = res.read_text() + ('\n[[entry]]\nkind = "confirm_reported_value"\n'
                              'record_digest = "sha256:' + "a" * 64 + '"\n'
                              'independent_source = "https://issuer.example 2026-12-08 sha256:' + "b" * 64 + '"\n'
                              'reviewer = "qa"\nreplacement_digest = "sha256:' + "c" * 64 + '"\nauthor = "irbux"\n'
                              '[entry.replacement]\nsymbol = "SPY"\nex_date = "2015-06-01"\nkind = "split"\nnew = "2"\nold = "1"\n')
    target = tmp_path / "resolutions.toml"
    target.write_text(text)
    with pytest.raises(Exception) as exc:
        load_resolutions(target)
    assert "replacement" in str(exc.value)


def test_second_distribution_cannot_supply_the_replacement_digest(tmp_path, monkeypatch):
    from trada.data.events import Dividend
    from trada.data.cache import event_content_digest, events_to_rows
    ex = date(2006, 3, 15)

    class TwoDividends(_SyntheticSource):
        def fetch_events(self, s, start, end):
            if s != "SPY":
                return (), ()
            big = Dividend(s, ex, D(20), date(2006, 3, 30),
                           announced_on=date(2006, 3, 1), evidence_kind="date_only")
            small = Dividend(s, ex, D("0.20"), date(2006, 3, 31),
                             announced_on=date(2006, 3, 1), evidence_kind="date_only")
            return (big, small), ()

        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "SPY":
                return bars
            factor = 1 + D("20.20") / next(b.close for b in bars if b.day == ex)
            return tuple(replace(b, vendor_adj_close=(b.close * factor).quantize(D("0.000001")))
                         if b.day >= ex else replace(b, vendor_adj_close=b.close)
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = TwoDividends(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64  # the large-dividend flag blocks before any confirmation
    pd = repo / "prereg"
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, pd, cache, research)
    flags = res["blocking"]
    assert len(flags) == 1, [i.detail for i in flags]
    rd = flags[0].record_digest
    big, small = src.fetch_events("SPY", ex, ex)[0]
    big_hash = event_content_digest(events_to_rows((big,), (), ()))
    small_hash = event_content_digest(events_to_rows((small,), (), ()))
    assert big_hash != small_hash
    sha = _issuer_copy(research, b"SPY pays USD 0.20 per share on the March 15 2006 ex-date.")
    res_path = repo / "prereg" / "base-trend-001.resolutions.toml"
    base_text = res_path.read_text()
    # The small distribution's digest must NOT clear the large-dividend flag.
    _append(repo, _confirmation_toml(rd, small_hash,
                                     independent_source=f"https://issuer.example/2006-notice 2026-12-08 sha256:{sha}"))
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)
    # The exact flagged event's digest clears it.
    res_path.write_text(base_text + _confirmation_toml(
        rd, big_hash, independent_source=f"https://issuer.example/2006-big 2026-12-08 sha256:{sha}"))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)


def test_two_equal_distributions_need_their_own_confirmations(tmp_path, monkeypatch):
    from dataclasses import replace
    from trada.data.events import Dividend
    from trada.data.cache import event_content_digest, events_to_rows
    ex = date(2006, 3, 15)

    class TwoEqual(_SyntheticSource):
        def fetch_events(self, s, start, end):
            if s != "SPY":
                return (), ()
            a = Dividend(s, ex, D(20), date(2006, 3, 30),
                         announced_on=date(2006, 3, 1), evidence_kind="date_only")
            b = Dividend(s, ex, D(20), date(2006, 3, 31),
                         announced_on=date(2006, 3, 1), evidence_kind="date_only")
            return (a, b), ()

        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "SPY":
                return bars
            factor = 1 + D(40) / next(b.close for b in bars if b.day == ex)
            return tuple(replace(b, vendor_adj_close=(b.close * factor).quantize(D("0.000001")))
                         if b.day >= ex else replace(b, vendor_adj_close=b.close)
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = TwoEqual(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    pd = repo / "prereg"
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, pd, cache, research)
    flags = [i for i in res["report"].issues
             if i.is_flag and i.check == 3 and i.detail.startswith("dividend above")]
    assert len(flags) == 2, [i.detail for i in flags]
    # The full event identity makes the two equal distributions distinct observations.
    assert flags[0].record_digest != flags[1].record_digest
    a, b = src.fetch_events("SPY", ex, ex)[0]
    a_hash = event_content_digest(events_to_rows((a,), (), ()))
    sha = _issuer_copy(research, b"SPY pays USD 20 per share, pay date 2006-03-30.")
    _append(repo, _confirmation_toml(flags[0].record_digest, a_hash,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example/notice"))
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)  # the second equal distribution still blocks
