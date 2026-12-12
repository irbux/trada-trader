"""Fixes after the first fetch check (addendum items 16, 17, 18 and the token follow-up).

Item 16: required SHV coverage starts at its first trading session 2007-01-11, not the
inception 2007-01-05; the fetch still requests from the inception.
Item 17: a supply_missing_fact resolution fills the empty notice date of one split row,
changes no other field, and the snapshot stores the completed row. Check 11 then judges
the completed row with the A.8 known-terms rule. Any other use stops the check.
Item 18: a refused fetch check prints each blocking issue's record digest and the digest
of the unchanged record, no price and no return.
Follow-up: fetch bars with no EODHD_API_TOKEN refuses before any request.

Each fix-test fails on the head before its fix and passes on this branch.
"""

from __future__ import annotations

import csv
import json
import os
import re
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.data.bars import regular_bar
from trada.data.cache import event_content_digest, event_record_identity, events_to_rows
from trada.data.events import Dividend
from trada.prereg import load_registration
from tests.test_review_round5_research import (
    _fetch_env, _field_evidence, _passing_fetch_env, _SyntheticSource)
from tests.test_prb_confirmations import _issuer_copy, _append
from tests.test_prb_round3_review1 import _SplitSource, EX
from tests.test_prb_round4_final import _snapshot, _authorize, _guarded

FIRST_SESSION = date(2007, 1, 11)
NOTICE = date(2006, 5, 1)  # before the decision session of the 2006-06-01 ex-date


# --- item 16: SHV coverage starts at the first trading session -----------------------

def test_shv_from_first_session_passes_check1(tmp_path, monkeypatch):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src.shv_start = FIRST_SESSION
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0


def test_shv_starting_after_first_session_fails_check1(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src.shv_start = date(2007, 1, 12)  # the first session 2007-01-11 is missing
    assert trada_fetch.main("bars", source_obj=src) == 0
    capsys.readouterr()
    assert trada_fetch.main("check", source_obj=src) == 64
    assert "2007-01-11" in capsys.readouterr().out


# --- item 17: supply_missing_fact fills one split notice -----------------------------

def _setup_split(tmp_path, monkeypatch):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=None)
    assert trada_fetch.main("bars", source_obj=src) == 0
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, prereg_dir, cache, research)
    issues = [i for i in res["report"].issues
              if i.check == 11 and i.detail.startswith("split not known")]
    assert len(issues) == 1, [i.detail for i in res["report"].issues]
    split = res["history"].splits["SPY"][0]
    return repo, research, src, p, issues[0], split


def _completed_digest(split, announced_on=NOTICE, kind="date_only", notice_time=None, **extra):
    completed = replace(split, announced_on=announced_on, evidence_kind=kind,
                        announced_at=notice_time, **extra)
    return event_content_digest(events_to_rows((), (completed,), ()))


def _supply_toml(record_digest, replacement_digest, *, announced_on, independent_source,
                 quoted, kind="date_only", notice_time="", reviewer="qa", author="irbux",
                 source_url=None, entry_kind="supply_missing_fact"):
    if source_url is None:
        m = re.search(r"[A-Za-z][A-Za-z0-9+.-]*://[^\s]+", independent_source)
        source_url = m.group(0) if m else ""
    lines = ['\n[[entry]]', f'kind = "{entry_kind}"', f'record_digest = "{record_digest}"',
             f'source_url = "{source_url}"', f'independent_source = "{independent_source}"',
             f'reviewer = "{reviewer}"', f'replacement_digest = "{replacement_digest}"',
             f'author = "{author}"', f'announced_on = "{announced_on}"',
             f'announcement_evidence_kind = "{kind}"', f'quoted = "{quoted}"']
    if notice_time:
        lines.append(f'announcement_time = "{notice_time}"')
    return "\n".join(lines) + "\n"


def _good_supply(repo, research, issue, split, *, announced_on=NOTICE, kind="date_only",
                 notice_time="", reviewer="qa", author="irbux", source_url=None,
                 quoted=None, record_digest=None, replacement_digest=None,
                 entry_kind="supply_missing_fact"):
    from datetime import time
    # The quotation states exactly one date (the notice date) and, for date_time, exactly
    # one US Eastern time (item 17: one fact per quotation, the evidence supports both).
    statement = f"issuer announces the split on {announced_on.isoformat()}"
    if kind == "date_time" and notice_time:
        statement += f" at {notice_time} ET"
    sha = _issuer_copy(research, statement.encode())
    if quoted is None:
        quoted = statement
    repd = replacement_digest if replacement_digest is not None else _completed_digest(
        split, announced_on=announced_on, kind=kind,
        notice_time=time.fromisoformat(notice_time) if notice_time else None)
    rd = record_digest if record_digest is not None else issue.record_digest
    _append(repo, _supply_toml(rd, repd, announced_on=announced_on.isoformat(),
                               kind=kind, notice_time=notice_time, reviewer=reviewer,
                               author=author, source_url=source_url, quoted=quoted,
                               entry_kind=entry_kind,
                               independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    return sha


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


# --- item 18: the refusal prints the record and unchanged-record digests -------------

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


# --- follow-up: fetch bars refuses without the credential before any request ---------

def test_fetch_bars_refuses_without_token_before_any_request(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    # clean_env removes EODHD_API_TOKEN; the real fetch path must refuse before a request.
    calls = []

    def opener(url):
        calls.append(url)
        return b"[]"

    code = trada_fetch.main("bars", opener=opener)
    assert code == 64
    out = capsys.readouterr().out
    assert "refused" in out and "EODHD_API_TOKEN" in out
    assert calls == []  # no request was made
    assert "https://" not in out  # no URL or key is printed


# --- item 20: correct_fact corrects the close of one flagged regular bar --------------

CORRECT_DAY = date(2006, 1, 10)


class _CorrectSource(_SyntheticSource):
    """SPY jumps to 200 on CORRECT_DAY (a check-3 large move) with low 95 and high 205,
    so a corrected close can lie within the range. Every bar keeps vendor_adj_close equal
    to its close and there are no events, so the adjustment checks agree."""

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        out = []
        for b in bars:
            if b.day == CORRECT_DAY and b.close is not None:
                out.append(regular_bar(b.day, D(200), D(205), D(95), D(200), b.volume, D(200)))
            else:
                out.append(b)
        return tuple(out)


class _CentCorrectSource(_SyntheticSource):
    """SPY trades near 19.30 around CORRECT_DAY, which carries the delivered close 24.24
    (a check-3 large move) with low 20.10 and high 24.24: the EEM 2008-10-28 shape. A
    corrected close of 23.34 lies within the range and within a fifth of both neighbors,
    so after the correction only the corrected bar's own flag remains (confirmed)."""

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        prior = next(b.close for b in bars if b.day == date(2006, 1, 9))
        scale = D("19.30") / prior
        out = []
        for b in bars:
            if b.day == CORRECT_DAY:
                out.append(regular_bar(b.day, D("20.64"), D("24.24"), D("20.10"), D("24.24"),
                                       b.volume, D("24.24")))
            else:
                out.append(regular_bar(b.day, b.open * scale, b.high * scale, b.low * scale,
                                       b.close * scale, b.volume, b.vendor_adj_close * scale))
        return tuple(out)


def _setup_correct(tmp_path, monkeypatch, *, source_cls=_CorrectSource):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = source_cls(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, prereg_dir, cache, research)
    flags = [i for i in res["report"].issues if i.check == 3
             and i.detail.startswith("close-to-close change") and i.day == CORRECT_DAY]
    assert len(flags) == 1, [i.detail for i in res["report"].issues]
    bar = res["history"].bar_on("SPY", CORRECT_DAY)
    return repo, research, src, p, flags[0], bar


def _corrected_digest(bar, close):
    from trada.data.cache import bar_to_row, bar_content_digest
    return bar_content_digest([bar_to_row(replace(bar, close=close))])


def _two_copies(research, close_str):
    sha1 = _issuer_copy(research, f"issuer one reports the close {close_str} on 2006-01-10".encode())
    sha2 = _issuer_copy(research, f"issuer two reports the close {close_str} on 2006-01-10".encode())
    return sha1, sha2


def _correct_toml(record_digest, replacement_digest, *, corrected_close, sha1, sha2,
                  quoted1=None, quoted2=None, url1="https://issuer-one.example/notice",
                  url2="https://issuer-two.example/notice", reviewer="qa", author="irbux"):
    q1 = quoted1 if quoted1 is not None else f"the close {corrected_close}"
    q2 = quoted2 if quoted2 is not None else f"the close {corrected_close}"
    lines = ['\n[[entry]]', 'kind = "correct_fact"', f'record_digest = "{record_digest}"',
             f'source_url = "{url1}"',
             f'independent_source = "issuer one notice 2026-12-08 sha256:{sha1}"',
             f'quoted = "{q1}"',
             f'source_url_2 = "{url2}"',
             f'independent_source_2 = "issuer two notice 2026-12-08 sha256:{sha2}"',
             f'quoted_2 = "{q2}"',
             f'corrected_close = "{corrected_close}"',
             f'replacement_digest = "{replacement_digest}"',
             f'reviewer = "{reviewer}"', f'author = "{author}"']
    return "\n".join(lines) + "\n"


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


# --- PR #9 fix round 1: the evidence must state the notice date, time and close -------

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


# --- PR #9 fix round 2: one fact per quotation (items 17, 20) -------------------------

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


# --- PR #9 fix round 3: complete notice date and the JSON array separator (items 17, 20) --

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
