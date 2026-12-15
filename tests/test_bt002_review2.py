"""Fixes of PR #11 review round 2 at f4b9b53.

SME report trada-0004-pr11-sme-f4b9b53.md and reviewer report
trada-0004-pr11-review-f4b9b53.md:

1. Blocker (SME 1): a split notice is bound to the split it describes. The private file
   quotes the first split-adjusted trading date from the same saved copy; it must equal
   the flagged ex-date.
2. The run identity labels the first SHV session 2007-01-11 (SME 2, reviewer follow-up 3).
3. Preview and snapshot refuse a committed check-12 confirmation that is not applied
   (reviewer 1, SME follow-up 4).

The issuer texts below are invented fixtures with the shape of the archived notices: a
2005 release for 4 funds and a 2008 supplement for 1 fund. The 5 split events are those of
the registered funds: EEM, IJR and EFA 3-for-1 and IYR 2-for-1 on 2005-06-09, and EEM
3-for-1 on 2008-07-24.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.data.events import Split
from tests.support.bt002 import (Bt2Source, Env, accept, bt2_repo, capture, commit, confirm, entry_toml,
                                 git, guard, issuer_copy, quotation_file, write_evidence, write_kibot)

EX_2005 = date(2005, 6, 9)
EX_2008 = date(2008, 7, 24)
SPLITS = {("EEM", EX_2005): 3, ("IJR", EX_2005): 3, ("EFA", EX_2005): 3, ("IYR", EX_2005): 2,
          ("EEM", EX_2008): 3}

RELEASE_2005 = (
    "For Immediate Release\n"
    "Example Funds Announce Share Splits\n"
    "San Francisco, May 25, 2005 - The boards authorized a three-for-one or two-for-one split "
    "of the funds listed below for holders of record on June 6, 2005, payable on June 8, 2005. "
    "Fund shares will begin trading on a split-adjusted basis on June 9, 2005.\n"
    "EEM 3.0\nIJR 3.0\nEFA 3.0\nIYR 2.0\n")
SUPPLEMENT_2008 = (
    "Example Inc. Supplement dated July 11, 2008 to the Prospectus dated January 1, 2008 for the "
    "Example Emerging Markets Fund\n"
    "The board authorized a 3 for 1 split of the shares of the Fund for holders of record on "
    "July 21, 2008, effective after the close of trading on July 23, 2008. Fund shares will begin "
    "trading on a split-adjusted basis on July 24th.\n")
NOTICES = {
    "release_2005": dict(copy=RELEASE_2005, heading="Example Funds Announce Share Splits\nSan Francisco, ",
                         quoted="May 25, 2005", announced_on=date(2005, 5, 25),
                         effective="Fund shares will begin trading on a split-adjusted basis on June 9, 2005."),
    "supplement_2008": dict(copy=SUPPLEMENT_2008, heading="Example Inc. Supplement dated ",
                            quoted="July 11, 2008", announced_on=date(2008, 7, 11),
                            effective="Fund shares will begin trading on a split-adjusted basis on July 24th."),
}


class _FiveSplitsSource(Bt2Source):
    """The 5 registered split events with no notice date. Prices before an ex-date are
    the unadjusted prices: the post-split price times the split factor."""

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        out = []
        for b in bars:
            factor = D(1)
            for (sym, ex), f in SPLITS.items():
                if sym == symbol and b.day < ex:
                    factor *= f
            if factor != 1 and b.close is not None:
                b = replace(b, open=b.open * factor, high=b.high * factor, low=b.low * factor,
                            close=b.close * factor)
            out.append(b)
        return tuple(out)

    def fetch_events(self, symbol, start, end):
        splits = tuple(Split(sym, ex, D(f), D(1), announced_on=None, evidence_kind=None)
                       for (sym, ex), f in sorted(SPLITS.items()) if sym == symbol and start <= ex <= end)
        return (), splits


def _five_env(tmp_path, monkeypatch):
    repo, research, p = bt2_repo(tmp_path, monkeypatch)
    src = _FiveSplitsSource(p)
    second = write_kibot(research, src, p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(research, p, second)))
    env = Env(repo, research, p, src, monkeypatch)
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=src)
    assert rc == 0, out + err
    res = env.result()
    issues = {(i.symbol, i.day): i for i in res["report"].issues
              if i.check == 11 and i.detail.startswith("split not known")}
    assert set(issues) == set(SPLITS), [(i.check, i.symbol, i.day, i.detail) for i in res["report"].issues]
    others = [i for i in res["report"].issues if i.check != 11]
    assert not others, [(i.check, i.symbol, i.day, i.detail) for i in others]
    splits = {(s.symbol, s.ex_date): s for sym in res["history"].splits for s in res["history"].splits[sym]}
    return env, issues, splits


def _entry(env, issue, split, notice):
    from trada.data.cache import event_content_digest, events_to_rows
    n = NOTICES[notice]
    sha = issuer_copy(env.research, n["copy"])
    completed = replace(split, announced_on=n["announced_on"], evidence_kind="date_only", announced_at=None)
    qsha = quotation_file(env.research, {
        "schema": "trada/quotation/1", "finding_digest": issue.record_digest, "field": "split_notice_date",
        "notice": {"copy_sha256": sha, "quoted": n["quoted"], "heading": n["heading"],
                   "effective_quoted": n["effective"]}})
    return entry_toml(kind="supply_missing_fact", record_digest=issue.record_digest,
                      source_url="https://issuer.example/notice",
                      independent_source=f"https://issuer.example/notice 2026-12-12 sha256:{sha}",
                      reviewer="qa",
                      replacement_digest=event_content_digest(events_to_rows((), (completed,), ())),
                      author="irbux", announced_on=n["announced_on"].isoformat(),
                      announcement_evidence_kind="date_only", quotation_sha256=qsha)


def _supplies(env, issues, splits, *, eem_2008="supplement_2008"):
    text = ""
    for key in sorted(SPLITS):
        notice = eem_2008 if key == ("EEM", EX_2008) else "release_2005"
        text += _entry(env, issues[key], splits[key], notice)
    return text


def test_1_the_2005_release_clears_4_funds_and_the_2008_supplement_clears_the_2008_split(tmp_path, monkeypatch):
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


def test_1_the_2005_release_is_refused_for_the_2008_split(tmp_path, monkeypatch):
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


def test_1_the_2008_supplement_is_refused_for_a_2005_split(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    env.append(_entry(env, issues[("IJR", EX_2005)], splits[("IJR", EX_2005)], "supplement_2008"))
    rc, out, _ = env.check()
    assert rc == 64
    # The 2008 notice date is after the 2005 ex-date: the existing notice-date check refuses it.
    assert "the notice date is on or after the ex-date" in out


@pytest.mark.parametrize("effective,match", [
    (None, "no notice quotation with its heading and its first split-adjusted trading date"),
    ("payable on June 8, 2005. Fund shares will begin trading on a split-adjusted basis on June 9, 2005.",
     "must state exactly 1 date"),
    ("for holders of record on June 6, 2005", "does not name the start of split-adjusted trading"),
    ("Fund shares will begin trading on a split-adjusted basis on June 9, 20",
     "not complete at its position in the saved copy"),
    ("Fund shares will begin trading on a split-adjusted basis on June 9",
     "not complete at its position in the saved copy"),
])
def test_1_the_effective_passage_refusals(tmp_path, monkeypatch, effective, match):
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


# --- the 2026-12-14 reviewer test, finding 1: the year of the effective date ----------------

def _eem_2008_notice(monkeypatch, stated):
    """The 2008 supplement with its effective date written as ``stated``."""
    n = dict(NOTICES["supplement_2008"])
    n["copy"] = n["copy"].replace("July 24th", stated)
    n["effective"] = n["effective"].replace("July 24th", stated)
    monkeypatch.setitem(NOTICES, "supplement_2008", n)


@pytest.mark.parametrize("stated,match", [
    ("July 24, 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("July 24th, 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("July 24th 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("24th July 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("24 July 2009", "the first split-adjusted trading date 2009-07-24, not the flagged ex-date 2008-07-24"),
    ("Jul 24th 2009", "the effective passage must state exactly 1 date"),
    ("July 24th of 2009", "the effective passage states a year that is not part of its date"),
])
def test_review_1_a_notice_with_another_year_is_refused_by_preview_snapshot_and_guard(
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


@pytest.mark.parametrize("stated", ["July 24th", "July 24th, 2008", "24th July 2008"])
def test_review_1_a_notice_with_the_split_year_or_no_year_clears_the_split(tmp_path, monkeypatch, stated):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_notice(monkeypatch, stated)
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


def _eem_2008_copy_and_quote(monkeypatch, copy_stated, quoted_stated):
    """The 2008 supplement: the saved copy states the effective date as ``copy_stated``,
    and the quotation ends with ``quoted_stated`` (with no final period)."""
    n = dict(NOTICES["supplement_2008"])
    n["copy"] = n["copy"].replace("July 24th.", copy_stated + ".")
    n["effective"] = n["effective"].replace("July 24th.", quoted_stated)
    assert n["effective"] in n["copy"]
    monkeypatch.setitem(NOTICES, "supplement_2008", n)


def _check_and_snapshot(env, issues, splits, match):
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert match in out, out
    assert not (env.research / "snapshots" / "vintage-1").exists()


@pytest.mark.parametrize("copy_stated", ["July 24th of 2009", "July 24th in 2009", "July 24th, \u201909",
                                         "July 24th, '09", "July 24th (2009)", "July 24th, \u201908"])
def test_review_r1_1_a_copy_with_a_year_after_the_cut_quotation_is_refused(tmp_path, monkeypatch, copy_stated):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_copy_and_quote(monkeypatch, copy_stated, "July 24th")
    _check_and_snapshot(env, issues, splits, "the saved copy states another year after the first "
                                             "split-adjusted trading date")


@pytest.mark.parametrize("quoted_stated", ["July 24th, \u201909", "July 24th, '09", "July 24th, \u201908"])
def test_review_r1_1_a_quotation_with_a_2_digit_year_is_refused(tmp_path, monkeypatch, quoted_stated):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_copy_and_quote(monkeypatch, quoted_stated, quoted_stated)
    _check_and_snapshot(env, issues, splits, "the effective passage states a year that is not part of its date")


def test_review_r1_1_a_copy_with_the_notice_year_after_the_cut_quotation_passes(tmp_path, monkeypatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_copy_and_quote(monkeypatch, "July 24th of 2008", "July 24th")
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


ANOTHER_YEAR = "the saved copy states another year after the first split-adjusted trading date"
NOT_COMPLETE = "the first split-adjusted trading date is not complete at its position in the saved copy"


@pytest.mark.parametrize("copy_stated,quoted_stated,match", [
    ("July 24th of\n2009", "July 24th", ANOTHER_YEAR),
    ("July 24th,\n'09", "July 24th", ANOTHER_YEAR),
    ("July 24th,\n\u201909", "July 24th", ANOTHER_YEAR),
    ("July 24th\n2009", "July 24th", NOT_COMPLETE),
    ("July 24th (\n2009)", "July 24th", ANOTHER_YEAR),
    ("July 24th of\n  2009", "July 24th", ANOTHER_YEAR),
    ("July 24th, 09", "July 24th", ANOTHER_YEAR),
    ("July 24th, 09", "July 24th, 09", ANOTHER_YEAR),
    ("July 24th 09", "July 24th 09", ANOTHER_YEAR),
    ("July 24th, 08", "July 24th, 08", ANOTHER_YEAR),
    ("July 24th,\n08", "July 24th", ANOTHER_YEAR),
])
def test_review_r2_1_a_year_that_continues_the_date_across_whitespace_is_refused(
        tmp_path, monkeypatch, copy_stated, quoted_stated, match):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_copy_and_quote(monkeypatch, copy_stated, quoted_stated)
    _check_and_snapshot(env, issues, splits, match)


@pytest.mark.parametrize("copy_stated", ["July 24th.\nThe 2009 annual report follows",
                                         "July 24th of\n2008"])
def test_review_r2_1_a_yearless_date_or_the_notice_year_on_the_next_line_passes(
        tmp_path, monkeypatch, copy_stated):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_copy_and_quote(monkeypatch, copy_stated, "July 24th")
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


@pytest.mark.parametrize("text,day", [
    ("August 1st, 2009", date(2009, 8, 1)), ("July 2nd, 2009", date(2009, 7, 2)),
    ("July 3rd, 2009", date(2009, 7, 3)), ("July 24th, 2009", date(2009, 7, 24)),
    ("1st August 2009", date(2009, 8, 1)), ("22nd July 2008", date(2008, 7, 22)),
])
def test_review_1_an_ordinal_day_is_read_with_its_year(text, day):
    from trada.data.quality import _stated_dates
    assert _stated_dates(f"trading on a split-adjusted basis on {text}.") == {day}


# --- 2. the first SHV session in the run identity --------------------------------------------

def test_2_the_run_identity_labels_the_first_shv_session(tmp_path, monkeypatch, capsys):
    from tests.support.bt002 import passing_env
    from tests.test_prb_round4_final import _guarded
    env = passing_env(tmp_path, monkeypatch)
    accept(env)
    monkeypatch.setenv("TRADA_CODE_COMMIT", git(env.repo, "rev-parse", "HEAD"))
    code, out, err, _ = _guarded(env.repo, monkeypatch, capsys, variant="1",
                                 reg=env.prereg_dir / "base-trend-002.toml")
    assert code == 0, err
    identity = json.loads(out)["identity"]
    assert identity["risk_free_proxy_first_session"] == "2007-01-11"
    assert identity["risk_free_train1_convention"] == "rate_zero_before_proxy_inception"


def test_2_the_fetch_request_still_starts_at_the_shv_inception():
    from trada.data.quality import SHV_FIRST_SESSION, SHV_INCEPTION
    assert (SHV_INCEPTION, SHV_FIRST_SESSION) == (date(2007, 1, 5), date(2007, 1, 11))


# --- 3. a committed check-12 confirmation that is not applied ---------------------------------

def test_3_a_stale_check_12_confirmation_stops_preview_and_snapshot(tmp_path, monkeypatch):
    """The reviewer's case: a confirmation made from final-row digests stays in the file
    next to the valid raw confirmation. Both commands refuse and write nothing."""
    from tests.support.bt002 import bar_digest, correct
    from tests.test_bt002_quotations import DAY, SYM, _gap_env
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("1.05"))
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, found["close"].record_digest, SYM, DAY, "close", str(new))
    res = env.result()
    final = next(i for i in res["report"].issues if i.check == 12 and i.inputs["field"] == "open")
    confirm(env, final, replacement=bar_digest(res["history"].bar_on(SYM, DAY)))
    confirm(env, found["open"])
    commit(env.repo, "entries")
    ledger = env.research / "ledger" / "run-ledger.jsonl"
    before = ledger.read_text()
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert f"resolution {final.record_digest}: the committed check-12 confirmation is not applied" in out
    assert not (env.research / "snapshots" / "vintage-1").exists()
    assert ledger.read_text() == before  # no receipt


def test_3_a_confirmation_whose_finding_disappeared_stops_preview(tmp_path, monkeypatch):
    """The SME case: the reference changes after the confirmation, so the finding is gone
    and the old entry is not applied."""
    from tests.test_bt002_quotations import DAY, SYM, _gap_env
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    confirm(env, finding)
    second = write_kibot(env.research, env.src, env.p)  # the refreshed reference agrees
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    assert env.findings(reason="price_gap") == []
    rc, out, _ = env.check()
    assert rc == 64
    assert "the committed check-12 confirmation is not applied" in out


@pytest.mark.parametrize("saved,quoted", [
    ("2009 July 24th is the first day of split-adjusted trading.",
     "July 24th is the first day of split-adjusted trading."),
    ("Fund shares will begin trading on a split-adjusted basis on July 24th-09.",
     "Fund shares will begin trading on a split-adjusted basis on July 24th-09."),
    ("Fund shares will begin trading on a split-adjusted basis on July 24th,\n\n(2009).",
     "Fund shares will begin trading on a split-adjusted basis on July 24th"),
], ids=["leading", "hyphen", "parentheses"])
def test_review_r3_wrong_year_on_either_side_of_date(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, saved: str, quoted: str) -> None:
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    notice = NOTICES["supplement_2008"]
    copy = notice["copy"].replace(notice["effective"], saved)
    assert quoted in copy
    monkeypatch.setitem(NOTICES, "supplement_2008", dict(notice, copy=copy, effective=quoted))
    _check_and_snapshot(env, issues, splits, "the saved copy states another year")


def test_review_r3_yearless_date_with_opening_time(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    _eem_2008_notice(monkeypatch, "July 24th, 09:30 ET")
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors
