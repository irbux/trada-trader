"""Split notices: the notice date, the effective date and its year."""

from dataclasses import replace
from datetime import date
from pathlib import Path

import pytest

from tests.support.bt002 import (
    _entry,
    _five_env,
    _supplies,
    accept,
    commit,
    entry_toml,
    EX_2005,
    guard,
    issuer_copy,
    NOTICES,
    quotation_file,
)
from tests.test_bt002_guard import _split_env


COPY = ("Example Trust\nSupplement dated May 1, 2006 to the Prospectus dated January 1, 2006 "
        "for the Example Index Fund\nSplit notice: shareholders of record on May 15, 2006 receive "
        "3 shares for each share held.\nFund shares will begin trading on a split-adjusted basis "
        "on June 1, 2006.\n")


EFFECTIVE = "Fund shares will begin trading on a split-adjusted basis on June 1, 2006."


def _notice_entry(env, issue, split, *, heading, quoted, announced_on):
    from trada.data.cache import event_content_digest, events_to_rows
    sha = issuer_copy(env.research, COPY)
    completed = replace(split, announced_on=announced_on, evidence_kind="date_only", announced_at=None)
    qsha = quotation_file(env.research, {"schema": "trada/quotation/1", "finding_digest": issue.record_digest,
                                         "field": "split_notice_date",
                                         "notice": {"copy_sha256": sha, "quoted": quoted, "heading": heading,
                                                    "effective_quoted": EFFECTIVE}})
    return entry_toml(kind="supply_missing_fact", record_digest=issue.record_digest,
                      source_url="https://issuer.example/notice",
                      independent_source=f"https://issuer.example/notice 2026-12-12 sha256:{sha}",
                      reviewer="qa",
                      replacement_digest=event_content_digest(events_to_rows((), (completed,), ())),
                      author="irbux", announced_on=announced_on.isoformat(),
                      announcement_evidence_kind="date_only", quotation_sha256=qsha)


GOOD = dict(heading="Supplement dated ", quoted="May 1, 2006", announced_on=date(2006, 5, 1))


BAD = {
    # The reviewer's 3 cases: case 1 is GOOD; cases 2 and 3 are below.
    "prospectus_heading": (dict(heading="Prospectus dated ", quoted="January 1, 2006",
                                announced_on=date(2006, 1, 1)), "does not name a split notice"),
    "split_after_supplement_date": (dict(heading="Supplement dated May 1, 2006 to the ",
                                         quoted="Prospectus dated January 1, 2006 for the Example Index Fund",
                                         announced_on=date(2006, 1, 1)), "another document"),
    # The SME case: the boundary falls after the supplement date.
    "split_before_to_the": (dict(heading="Supplement dated May 1, 2006",
                                 quoted=" to the Prospectus dated January 1, 2006 for the Example Index Fund",
                                 announced_on=date(2006, 1, 1)), "another document"),
    # The record date of the same notice is not its notice date.
    "record_date": (dict(heading="Split notice: shareholders of record on ",
                         quoted="May 15, 2006", announced_on=date(2006, 5, 15)), "another event date"),
}


def test_the_supplement_date_passes_preview_snapshot_and_guard(tmp_path, monkeypatch):
    env, issue, split = _split_env(tmp_path, monkeypatch)
    env.append(_notice_entry(env, issue, split, **GOOD))
    commit(env.repo, "supply")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    assert env.report()["supplies"][0]["announced_on"] == "2006-05-01"
    result = guard(env)
    assert result.ok, result.errors


@pytest.mark.parametrize("case", sorted(BAD))
def test_a_prospectus_or_record_date_is_refused_by_preview_snapshot_and_guard(tmp_path, monkeypatch, case):
    kw, match = BAD[case]
    env, issue, split = _split_env(tmp_path, monkeypatch)
    path = env.prereg_dir / "base-trend-002.resolutions.toml"
    frozen = path.read_text()
    # Preview and snapshot refuse the entry and write no snapshot.
    env.append(_notice_entry(env, issue, split, **kw))
    commit(env.repo, "bad supply")
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        if match:
            assert match in out, out
    assert not (env.research / "snapshots" / "vintage-1").exists()
    # The guard: accept a vintage with the valid supply, then commit the bad entry in its
    # place. The guard compares the committed entry with the accepted supply digest and
    # refuses it; it does not parse the notice again.
    path.write_text(frozen + _notice_entry(env, issue, split, **GOOD))
    commit(env.repo, "good supply")
    accept(env)
    assert guard(env).ok
    path.write_text(frozen + _notice_entry(env, issue, split, **kw))
    commit(env.repo, "bad supply after acceptance")
    result = guard(env)
    assert not result.ok
    text = " ".join(result.errors)
    assert match is None or match in text or "supply_missing_fact was not applied" in text, result.errors


FULL_DATE_ERROR = "the effective passage must state exactly 1 full date with a 4-digit year"


def test_the_2005_release_clears_4_funds_and_the_2008_supplement_clears_the_2008_split(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    stored = {(s["symbol"], s["ex_date"]): s["announced_on"] for s in env.report()["supplies"]}
    assert stored == {("EEM", "2005-06-09"): "2005-05-25", ("IJR", "2005-06-09"): "2005-05-25",
                      ("EFA", "2005-06-09"): "2005-05-25", ("IYR", "2005-06-09"): "2005-05-25",
                      ("EEM", "2008-07-24"): "2008-07-11"}
    result = guard(env)
    assert result.ok, result.errors


def test_the_2005_release_is_refused_for_the_2008_split(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    path = env.prereg_dir / "base-trend-002.resolutions.toml"
    frozen = path.read_text()
    env.append(_supplies(env, issues, splits, eem_2008="release_2005"))
    commit(env.repo, "wrong supply")
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert ("the notice gives the first split-adjusted trading date 2005-06-09, "
                "not the flagged ex-date 2008-07-24") in out
    assert not (env.research / "snapshots" / "vintage-1").exists()
    # The guard: a vintage accepted with the right supply, then the wrong entry committed.
    path.write_text(frozen + _supplies(env, issues, splits))
    commit(env.repo, "right supplies")
    accept(env)
    assert guard(env).ok
    path.write_text(frozen + _supplies(env, issues, splits, eem_2008="release_2005"))
    commit(env.repo, "wrong supply after acceptance")
    assert not guard(env).ok


def test_the_2008_supplement_is_refused_for_a_2005_split(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    env.append(_entry(env, issues[("IJR", EX_2005)], splits[("IJR", EX_2005)], "supplement_2008"))
    rc, out, _ = env.check()
    assert rc == 64
    # The 2008 notice date is after the 2005 ex-date: the existing notice-date check refuses it.
    assert "the notice date is on or after the ex-date" in out


@pytest.mark.parametrize("effective,match", [
    (None, "no notice quotation with its heading and its first split-adjusted trading date"),
    ("payable on June 8, 2005. Fund shares will begin trading on a split-adjusted basis on June 9, 2005.",
     FULL_DATE_ERROR),
    ("for holders of record on June 6, 2005", "does not name the start of split-adjusted trading"),
    ("Fund shares will begin trading on a split-adjusted basis on June 9, 20",
     FULL_DATE_ERROR),
    ("Fund shares will begin trading on a split-adjusted basis on June 9",
     FULL_DATE_ERROR),
])
def test_the_effective_passage_refusals(tmp_path, monkeypatch, effective, match):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    key = ("EFA", EX_2005)
    from trada.data.cache import event_content_digest, events_to_rows
    n = NOTICES["release_2005"]
    sha = issuer_copy(env.research, n["copy"])
    notice = {"copy_sha256": sha, "quoted": n["quoted"], "heading": n["heading"]}
    if effective is not None:
        notice["effective_quoted"] = effective
    qsha = quotation_file(env.research, {"schema": "trada/quotation/1", "finding_digest": issues[key].record_digest,
                                         "field": "split_notice_date", "notice": notice})
    completed = replace(splits[key], announced_on=n["announced_on"], evidence_kind="date_only")
    env.append(entry_toml(kind="supply_missing_fact", record_digest=issues[key].record_digest,
                          source_url="https://issuer.example/notice",
                          independent_source=f"https://issuer.example/notice 2026-12-12 sha256:{sha}",
                          reviewer="qa", replacement_digest=event_content_digest(events_to_rows((), (completed,), ())),
                          author="irbux", announced_on=n["announced_on"].isoformat(),
                          announcement_evidence_kind="date_only", quotation_sha256=qsha))
    rc, out, _ = env.check()
    assert rc == 64
    assert match in out, out


def _eem_2008_notice(monkeypatch, stated):
    """The 2008 supplement with its effective date written as ``stated``."""
    n = dict(NOTICES["supplement_2008"])
    n["copy"] = n["copy"].replace("July 24, 2008", stated)
    n["effective"] = n["effective"].replace("July 24, 2008", stated)
    monkeypatch.setitem(NOTICES, "supplement_2008", n)


@pytest.mark.parametrize("stated,match", [
    ("July 25, 2008", "not the flagged ex-date 2008-07-24"),
    ("July 24, 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("July 24th, 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("July 24th 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("24th July 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("24 July 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("Jul 24th 2009", FULL_DATE_ERROR),
    ("July 24th of 2009", FULL_DATE_ERROR),
])
def test_a_notice_with_another_year_is_refused_by_preview_snapshot_and_guard(
        tmp_path, monkeypatch, stated, match):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    path = env.prereg_dir / "base-trend-002.resolutions.toml"
    frozen = path.read_text()
    right = _supplies(env, issues, splits)
    _eem_2008_notice(monkeypatch, stated)
    wrong = _supplies(env, issues, splits)
    path.write_text(frozen + wrong)
    commit(env.repo, "wrong year")
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert match in out, out
    assert not (env.research / "snapshots" / "vintage-1").exists()
    # The guard: a vintage accepted with the right supply, then the wrong entry committed.
    path.write_text(frozen + right)
    commit(env.repo, "right supplies")
    accept(env)
    assert guard(env).ok
    path.write_text(frozen + wrong)
    commit(env.repo, "wrong year after acceptance")
    assert not guard(env).ok


@pytest.mark.parametrize("stated", ["July 24, 2008", "July 24th, 2008", "24th July 2008",
                                     "July 24 2008", "24 July 2008", "July 24,\n2008"])
def test_a_notice_with_the_split_year_clears_the_split(tmp_path, monkeypatch, stated):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_notice(monkeypatch, stated)
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


def _check_and_snapshot(env, issues, splits, match):
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert match in out, out
    assert not (env.research / "snapshots" / "vintage-1").exists()


_START = "Fund shares will begin trading on a split-adjusted basis on "


_CUT_DATES = (
    "July 24th of 2009", "July 24th in 2009", "July 24th, ’09", "July 24th, '09",
    "July 24th (2009)", "July 24th, ’08", "July 24th of 2008",
    "July 24th of\n2009", "July 24th,\n'09", "July 24th,\n’09", "July 24th\n2009",
    "July 24th (\n2009)", "July 24th of\n  2009", "July 24th, 09", "July 24th,\n08",
    "July 24th.\nThe 2009 annual report follows", "July 24th of\n2008", "July 24th,\n\n[2009]",
)


_INVALID_DATES = (
    "July 24th, ’09", "July 24th, '09", "July 24th, ’08", "July 24th, 09",
    "July 24th 09", "July 24th, 08", "July 24th", "July 24th‑09", "July 24th, 10 a.m. ET",
    "July 24th, 09:30 ET", "July 24, 2008 at 09:30 ET", "July 24,\n\n2008", "July 24, 08",
    "Jul 24, 2008", "24th of July 2008", "JULY 24, 2008", "2008-07-24", "07/24/2008",
    "July ２４, 2008", "24 July, 2008", "July 24, 2008 ²", "February 30, 2008",
)


@pytest.mark.parametrize("saved,quoted", [
    *((_START + text + ".", _START + "July 24th") for text in _CUT_DATES),
    *((_START + text + ".", _START + text + ".") for text in _INVALID_DATES),
    ("2009 July 24th is the first day of split-adjusted trading.",
     "July 24th is the first day of split-adjusted trading."),
    ("Fund shares will begin trading on a split-adjusted basis on July 24th-09.",
     "Fund shares will begin trading on a split-adjusted basis on July 24th-09."),
    ("Fund shares will begin trading on a split-adjusted basis on July 24th,\n\n(2009).",
     "Fund shares will begin trading on a split-adjusted basis on July 24th"),
])
def test_effective_passage_requires_one_full_date(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: str, quoted: str) -> None:
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    notice = NOTICES["supplement_2008"]
    copy = notice["copy"].replace(notice["effective"], saved)
    assert quoted in copy
    monkeypatch.setitem(NOTICES, "supplement_2008", dict(notice, copy=copy, effective=quoted))
    _check_and_snapshot(env, issues, splits, FULL_DATE_ERROR)


@pytest.mark.parametrize("text,day", [
    ("August 1st, 2009", date(2009, 8, 1)), ("July 2nd, 2009", date(2009, 7, 2)),
    ("July 3rd, 2009", date(2009, 7, 3)), ("July 24th, 2009", date(2009, 7, 24)),
    ("1st August 2009", date(2009, 8, 1)), ("22nd July 2008", date(2008, 7, 22)),
])
def test_an_ordinal_day_is_read_with_its_year(text, day):
    from trada.data.quality import _stated_dates
    assert _stated_dates(f"trading on a split-adjusted basis on {text}.") == {day}
