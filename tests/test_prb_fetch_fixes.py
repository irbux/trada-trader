"""Fixes after the first fetch check (addendum items 16, 17, 18 and the token follow-up).

Item 16: required SHV coverage starts at its first trading session 2007-01-11, not the
inception 2007-01-05; the fetch still requests from the inception.
Item 17: a supply_missing_fact resolution fills the empty notice date of one split row,
changes no other field, and the snapshot stores the completed row. Check 11 then judges
the completed row with the A.8 known-terms rule. Any other use stops the check.
Item 18: a refused fetch check prints each blocking issue's record digest and the digest
of the unchanged record, no price and no return.
Follow-up: fetch bars with no EODHD_API_TOKEN refuses before any request.

Each fix-test fails on 1ab69f0 (the merged PR #7 / PR #8 head) and passes on this branch.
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
                 quoted="issuer announces the split", record_digest=None,
                 replacement_digest=None, entry_kind="supply_missing_fact"):
    from datetime import time
    sha = _issuer_copy(research, b"issuer announces the split on 2006-05-01")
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


def _setup_correct(tmp_path, monkeypatch):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    src = _CorrectSource(p)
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