"""Items moved to the base-trend-002 code PR by design item 30 and the later reviews.

b. PR #9 round-3 follow-ups (qa-reports trada-0004-pr9-review-6da9ca1 findings 4 to 6 and
   trada-0004-pr9-sme-6da9ca1 follow-ups 6 and 7): clock times, confirmations on the final
   rows, the check-5 event digest.
c. trada-0004-pr9-review-73c21d3: in a JSON array, [99,100.25] is 2 numbers.
e. The PR #9 failure of test_invalid_supply_is_refused[notice_on_ex]: 2 test sessions
   shared 1 base folder.
Item d (the calendar identity and a renamed predecessor copy) is in
tests/test_bt002_registration_id.py. Each test fails on 2dd7f54.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import date, time
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.data.cache import event_content_digest, events_to_rows
from trada.data.events import Dividend, Split
from trada.data.quality import (QualityThresholds, _check_events, _quotation_clock_times,
                                quotation_number)
from tests.test_prb_confirmations import _append, _issuer_copy
from tests.test_prb_fetch_fixes import _completed_digest, _setup_split, _supply_toml, NOTICE


# --- item b: clock times in a split-notice quotation ----------------------------------------

def _timed_supply(repo, research, issue, split, *, copy, quoted, kind="date_time", notice_time="16:30"):
    sha = _issuer_copy(research, copy.encode())
    repd = _completed_digest(split, announced_on=NOTICE, kind=kind,
                             notice_time=time.fromisoformat(notice_time) if notice_time else None)
    _append(repo, _supply_toml(issue.record_digest, repd, announced_on=NOTICE.isoformat(), kind=kind,
                               notice_time=notice_time, quoted=quoted,
                               independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))


def _check(src, capsys):
    capsys.readouterr()
    rc = trada_fetch.main("check", source_obj=src)
    return rc, capsys.readouterr().out


def test_b_a_clock_cut_at_the_quotation_boundary_is_refused(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    copy = f"issuer announces the split on {NOTICE.isoformat()}, Eastern time: 4:30 PM"
    _timed_supply(repo, research, issue, split, copy=copy,
                  quoted=f"issuer announces the split on {NOTICE.isoformat()}, Eastern time: 4:30",
                  notice_time="04:30")
    rc, out = _check(src, capsys)
    assert rc == 64
    assert "not complete at its position in the saved copy" in out or "exactly one US Eastern notice time" in out


def test_b_the_complete_clock_passes(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    copy = f"issuer announces the split on {NOTICE.isoformat()}, Eastern time: 4:30 PM"
    _timed_supply(repo, research, issue, split, copy=copy, quoted=copy, notice_time="16:30")
    rc, out = _check(src, capsys)
    assert rc == 0, out


def test_b_a_clock_in_another_zone_is_counted(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    text = (f"issuer announces the split on {NOTICE.isoformat()} at 2:30 PM Pacific; "
            "the call starts at 3:00 PM ET")
    _timed_supply(repo, research, issue, split, copy=text, quoted=text, notice_time="15:00")
    rc, out = _check(src, capsys)
    assert rc == 64
    assert "exactly one US Eastern notice time" in out


def test_b_the_clock_parser_keeps_every_zone():
    times = _quotation_clock_times("at 2:30 PM Pacific; the call at 3:00 PM ET and 9:00 GMT")
    assert len(times) == 3


def test_b_a_date_only_supply_with_2_times_is_refused(tmp_path, monkeypatch, capsys):
    repo, research, src, p, issue, split = _setup_split(tmp_path, monkeypatch)
    text = f"issuer announces the split on {NOTICE.isoformat()} at 9:00 AM ET; call at 11:00 AM ET"
    _timed_supply(repo, research, issue, split, copy=text, quoted=text, kind="date_only", notice_time="")
    rc, out = _check(src, capsys)
    assert rc == 64
    assert "a date-only quotation states 2 clock times" in out


# --- item b: confirmations on the final rows ---------------------------------------------------

def test_b_a_confirmation_of_a_flag_that_a_correction_creates_clears_it(tmp_path, monkeypatch):
    """A close correction creates a new check-3 flag on the next session. The confirmation
    names the digest of that flag on the corrected rows; fetch verifies it on those rows."""
    from tests.support.bt002 import bar_digest, entry_toml, issuer_copy
    from tests.test_bt002_quotations import DAY, SYM, _gap_env
    from trada.data.quality import CHECK_SECOND_SOURCE

    def deep_low(b):
        return replace(b, low=(b.close * D("0.60")).quantize(D("0.0001")))
    env = _gap_env(tmp_path, monkeypatch, close_factor=D("0.70"), source_changes={(SYM, DAY): deep_low})
    finding = env.findings(reason="price_gap")[0]
    bar = env.bar(SYM, DAY)
    from tests.support.bt002 import correct
    correct(env, finding.record_digest, SYM, DAY, "close", str((bar.close * D("0.70")).quantize(D("0.01"))))
    res = env.result()
    new = [i for i in res["report"].issues if i.check == 3 and i.symbol == SYM and i.day > DAY]
    assert len(new) == 1, [(i.check, i.day, i.detail) for i in res["report"].issues]
    flag = new[0]
    assert flag.record_digest not in {i.record_digest for i in res["raw_report"].issues}
    copy = issuer_copy(env.research, f"{SYM} {flag.day} close confirmed by the issuer")
    nxt = res["history"].bar_on(SYM, flag.day)
    env.append(entry_toml(kind="confirm_reported_value", record_digest=flag.record_digest,
                          source_url="https://issuer.example/q",
                          independent_source=f"https://issuer.example/q 2026-12-12 sha256:{copy}",
                          reviewer="qa", replacement_digest=bar_digest(nxt), author="irbux"))
    rc, out, _ = env.check()
    assert rc == 0, out


# --- item b: the check-5 event digest -----------------------------------------------------------

def test_b_check_5_binds_the_dividend_event_when_a_split_shares_the_date():
    ex = date(2006, 6, 1)
    split = Split("SPY", ex, D(1), D(2), announced_on=date(2006, 5, 1), evidence_kind="date_only")
    div = Dividend("SPY", ex, D("0.10"), pay_date=None)
    th = QualityThresholds(D("0.2"), D("0.1"), 5, D("0.1"), D("10"), D("0.01"), D("0.01"), D("0.01"))
    issues = []
    _check_events("SPY", (div,), (split,), th, issues)
    five = [i for i in issues if i.check == 5]
    assert len(five) == 1 and five[0].inputs["event"]["kind"] == "dividend"
    from trada_fetch import _unchanged_record_digest
    assert _unchanged_record_digest(five[0], None) == event_content_digest(events_to_rows((div,), (), ()))
    assert _unchanged_record_digest(five[0], None) != event_content_digest(events_to_rows((), (split,), ()))


# --- item c: a JSON array --------------------------------------------------------------------------

@pytest.mark.parametrize("quoted,text,value", [
    ("[99,100.25]", '"close":[99,100.25]', None),
    ("99,100.25", '"close":[99,100.25]', None),
    ("100.25", '"close":[99,100.25]', D("100.25")),
    ("99", '"close":[99,100.25]', D("99")),
    ("23.34000015258789", '"close":[19.299999237060547,23.34000015258789]', D("23.34000015258789")),
    ("99,100.25", "total 99,100.25 USD", D("99100.25")),
    ("1,234.56", "price 1,234.56", D("1234.56")),
])
def test_c_a_json_array_separator_ends_a_number(quoted, text, value):
    assert quotation_number(quoted, text) == value


# --- item e: 1 base folder for each test session -------------------------------------------------

def test_e_each_session_has_its_own_base_folder(tmp_path):
    from tests.conftest import session_basetemp
    root = tmp_path / "repo"
    a = session_basetemp(root, os.getpid())
    b = session_basetemp(root, os.getpid() + 1)
    assert a != b and a.parent == b.parent == root / ".tmp" / "pytest"


def _configure(basetemp):
    from types import SimpleNamespace
    from tests.conftest import pytest_configure
    config = SimpleNamespace(option=SimpleNamespace(basetemp=basetemp))
    pytest_configure(config)
    return config.option.basetemp


def test_e_with_no_basetemp_the_session_uses_its_own_folder_in_the_repository(tmp_path, monkeypatch):
    import tests.conftest
    monkeypatch.setattr(tests.conftest, "REPO_ROOT", tmp_path / "repo")
    assert _configure(None) == str(tmp_path / "repo" / ".tmp" / "pytest" / f"run-{os.getpid()}")


def test_e_an_explicit_basetemp_is_kept(tmp_path, monkeypatch):
    import tests.conftest
    monkeypatch.setattr(tests.conftest, "REPO_ROOT", tmp_path / "repo")
    assert _configure(str(tmp_path / "custom")) == str(tmp_path / "custom")
    assert not (tmp_path / "repo").exists()


def test_e_a_new_session_keeps_the_folder_of_a_running_session(tmp_path):
    from tests.conftest import session_basetemp
    root = tmp_path / "repo"
    running = session_basetemp(root, os.getpid())
    running.mkdir()
    (running / "keep").write_text("x")
    dead = root / ".tmp" / "pytest" / "run-999999999"
    dead.mkdir()
    session_basetemp(root, os.getpid() + 1)
    assert (running / "keep").exists()
    assert not dead.exists()
