"""The guard checks of draft 1.5 for a schema-8 report, and the schema-8 split notice.

Draft 3.4 tests 13 and 40 (split notices); criteria 7 to 10 and 16. Each change of the
accepted report keeps its digest equal to the vintage entry and the ledger record, so the
guard must refuse the report on its content. Each test fails on 2dd7f54.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Split
from tests.support.bt002 import (CAL, FIXED_DAY, FIXED_SYMBOL, Bt2Source, Env, accept, bar_digest, capture, commit,
                                 confirm, correct, entry_toml, guard, issuer_copy, passing_env,
                                 quotation_file, rewrite_report, write_evidence, write_kibot)
from tests.test_bt002_quotations import DAY, SYM, _check3_digest, _gap_env, _move_env


def _refuses(env, text):
    result = guard(env)
    assert not result.ok
    assert any(text in e for e in result.errors), result.errors


def _confirmed_env(tmp_path, monkeypatch):
    """An accepted vintage with 1 confirmed SPY close finding."""
    env = _gap_env(tmp_path, monkeypatch)
    confirm(env, env.findings(reason="price_gap")[0])
    commit(env.repo, "entry")
    accept(env)
    assert guard(env).ok
    return env


def _missing_env(tmp_path, monkeypatch):
    """An accepted vintage with 1 SPY bar that has no Kibot row and 2 confirmations."""
    env = passing_env(tmp_path, monkeypatch, kibot_drop={SYM: (DAY,)})
    for finding in env.findings(reason="missing_kibot_bar"):
        confirm(env, finding)
    commit(env.repo, "entries")
    accept(env)
    assert guard(env).ok
    return env


# --- test 13 ---------------------------------------------------------------------------------

def test_13_the_unchanged_report_passes(tmp_path, monkeypatch):
    env = _confirmed_env(tmp_path, monkeypatch)
    rewrite_report(env, lambda doc: None)
    assert guard(env).ok


@pytest.mark.parametrize("case,match", [
    ("no_block", "report.json.second_source_check"),
    ("limit", "rule differs from the registration"),
    ("second_source", "rule differs from the registration"),
    ("omitted_symbol", "do not name each required symbol"),
    ("omitted_year", "omit or add a year"),
    ("not_reconciled", "do not reconcile with the snapshot"),
    ("no_disposition", "it needs exactly 1 disposition"),
    ("other_snapshot", "names another snapshot or scope"),
    ("applied_differs", "it differs from the committed entry"),
    ("not_applied", "the committed check-12 entry is not applied in the report"),
    ("no_fixed_close", "report.json.fixed_close"),
    ("schema_2", "not a passing schema-3 report"),
    ("final_bar", "the final bar digest differs from the snapshot"),
    ("empty_hosts", "empty vendor host list"),
])
def test_13_the_guard_refuses_an_incomplete_report(tmp_path, monkeypatch, case, match):
    env = _confirmed_env(tmp_path, monkeypatch)

    def change(doc):
        block = doc["second_source_check"]
        if case == "no_block":
            del doc["second_source_check"]
        elif case == "limit":
            block["rule"]["gross_error_limit_bps"] = "150"
        elif case == "second_source":
            block["rule"]["second_source"] = "other_daily"
        elif case == "omitted_symbol":
            del block["counts"]["SHV"]
            del block["inputs"]["SHV"]
        elif case == "omitted_year":
            del block["counts"]["SPY"]["2008"]
        elif case == "not_reconciled":
            block["counts"]["SPY"]["2006"]["in_band"] -= 1
        elif case == "no_disposition":
            block["findings"][0]["dispositions"] = []
        elif case == "other_snapshot":
            doc["snapshot_digest"] = "sha256:" + "0" * 64
        elif case == "applied_differs":
            block["applied"][0]["replacement_digest"] = "sha256:" + "1" * 64
        elif case == "not_applied":
            block["applied"] = []
            block["findings"][0]["dispositions"] = []
        elif case == "no_fixed_close":
            del doc["fixed_close"]
        elif case == "schema_2":
            doc["schema"] = "trada/acceptance/2"
        elif case == "final_bar":
            block["applied"][0]["final_bar_digest"] = "sha256:" + "2" * 64
        elif case == "empty_hosts":
            doc["vendor_hosts"] = []
    rewrite_report(env, change)
    _refuses(env, match)


def test_13_the_guard_refuses_a_snapshot_whose_eem_close_is_not_23_34(tmp_path: Path) -> None:
    errors = _priceless_report(tmp_path, 2, fixed_close=D("23.35"))
    assert "the fixed-close control EEM close on 2008-10-28 is not the registered value" in errors


# --- criteria 7 to 10 -------------------------------------------------------------------------

def test_7_the_guard_refuses_2_findings_with_the_same_digest(tmp_path, monkeypatch):
    env = _missing_env(tmp_path, monkeypatch)

    def change(doc):
        f = doc["second_source_check"]["findings"]
        f[1]["digest"] = f[0]["digest"]
    rewrite_report(env, change)
    _refuses(env, "2 findings with the same digest")


@pytest.mark.parametrize("key,value", [("field", "open"), ("symbol", "IVV"), ("session", "2006-07-13"),
                                       ("kind", "correct_fact"), ("reason", "vendor_bar_without_price")])
def test_8_each_disposition_matches_its_applied_entry(tmp_path, monkeypatch, key, value):
    env = _missing_env(tmp_path, monkeypatch)

    def change(doc):
        finding = next(f for f in doc["second_source_check"]["findings"] if f["field"] == "close")
        if key == "kind":
            finding["dispositions"][0]["kind"] = value
        else:
            finding[key] = value
    rewrite_report(env, change)
    _refuses(env, "its disposition does not match an applied entry")


def test_8_a_changed_reason_does_not_equal_the_counts(tmp_path, monkeypatch):
    env = _missing_env(tmp_path, monkeypatch)

    def change(doc):
        doc["second_source_check"]["findings"][0]["reason"] = "price_gap"
    rewrite_report(env, change)
    _refuses(env, "the findings of SPY 2006 do not equal the counts")


def test_9_an_applied_entry_that_clears_2_check_12_findings_is_refused(tmp_path, monkeypatch):
    env = _missing_env(tmp_path, monkeypatch)

    def change(doc):
        block = doc["second_source_check"]
        both = [f["digest"] for f in block["findings"]]
        block["applied"][0]["finding_digests"] = both
    rewrite_report(env, change)
    _refuses(env, "it must clear exactly 1 check-12 finding")


# --- the 2026-12-14 reviewer test, finding 3: the finding digests of an applied entry ----------

def _corrected_env(tmp_path, monkeypatch):
    """An accepted vintage with 1 SPY close correction of a check-12 finding and no check-3 flag."""
    env = _gap_env(tmp_path, monkeypatch)
    finding = env.findings(reason="price_gap")[0]
    assert not [i for i in env.result()["raw_report"].issues if i.check == 3]
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, finding.record_digest, SYM, DAY, "close", str(new))
    commit(env.repo, "entry")
    accept(env)
    assert guard(env).ok
    return env


def _changed_finding_digest(doc):
    block = doc["second_source_check"]
    ids = block["applied"][0]["finding_digests"]
    assert len(ids) == 1 and block["findings"][0]["digest"] == ids[0]
    ids[0] = block["findings"][0]["digest"] = "sha256:" + "b" * 64


def _added_finding_digest(doc):
    doc["second_source_check"]["applied"][0]["finding_digests"].append("sha256:" + "a" * 64)


@pytest.mark.parametrize("make_env", [_corrected_env, _confirmed_env])
def test_review_3_a_changed_finding_digest_is_refused(tmp_path, monkeypatch, make_env):
    env = make_env(tmp_path, monkeypatch)
    rewrite_report(env, _changed_finding_digest)
    _refuses(env, "its first finding digest is not the record digest of the entry")


def test_review_3_an_added_finding_digest_is_refused(tmp_path, monkeypatch):
    env = _corrected_env(tmp_path, monkeypatch)
    rewrite_report(env, _added_finding_digest)
    _refuses(env, "its joined digest is not the check-3 flag of its close")


def test_review_3_the_restored_report_passes_again(tmp_path, monkeypatch):
    env = _corrected_env(tmp_path, monkeypatch)
    original = env.report()
    rewrite_report(env, _added_finding_digest)
    assert not guard(env).ok
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))
    result = guard(env)
    assert result.ok, result.errors


def _joined_env(tmp_path, monkeypatch):
    """An accepted vintage with 1 close correction of the check-12 finding that joins the
    check-3 flag of the same close."""
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=True)
    digest3 = _check3_digest(env)
    gap = env.findings(reason="price_gap", symbol=SYM, field="close")[0]
    correct(env, gap.record_digest, SYM, DAY, "close", str((bar.close / D("1.30")).quantize(D("0.01"))))
    commit(env.repo, "entry")
    accept(env)
    applied = env.report()["second_source_check"]["applied"]
    assert [a["finding_digests"] for a in applied] == [[gap.record_digest, digest3]]
    return env


def test_review_3_a_joined_check_3_flag_of_the_same_close_passes(tmp_path, monkeypatch):
    env = _joined_env(tmp_path, monkeypatch)
    result = guard(env)
    assert result.ok, result.errors


def test_review_3_a_joined_digest_of_another_flag_or_no_flag_is_refused(tmp_path, monkeypatch):
    env = _joined_env(tmp_path, monkeypatch)
    later = [i for i in env.result()["raw_report"].issues
             if i.check == 3 and i.symbol == SYM and i.day > DAY and i.detail.startswith("close-to-close")]
    assert later, "the close falls back on the next session: a second check-3 flag"
    original = env.report()
    for other in (later[0].record_digest, "sha256:" + "a" * 64):
        def change(doc, other=other):
            doc["second_source_check"]["applied"][0]["finding_digests"][1] = other
        rewrite_report(env, change)
        _refuses(env, "its joined digest is not the check-3 flag of its close")
        rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))


# --- review round 1: the corrections list agrees with applied and the findings ------------------

def _joined_env_in_order(tmp_path, monkeypatch, order):
    """An accepted joined close correction. ``check12_first`` commits the check-12 digest,
    ``check3_first`` the check-3 flag (both orders are accepted)."""
    if order == "check12_first":
        return _joined_env(tmp_path, monkeypatch)
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=True)
    digest3 = _check3_digest(env)
    gap = env.findings(reason="price_gap", symbol=SYM, field="close")[0]
    correct(env, digest3, SYM, DAY, "close", str((bar.close / D("1.30")).quantize(D("0.01"))))
    commit(env.repo, "entry")
    accept(env)
    applied = env.report()["second_source_check"]["applied"]
    assert [a["finding_digests"] for a in applied] == [[digest3, gap.record_digest]]
    assert guard(env).ok
    return env


def _check12_digest(doc):
    return doc["second_source_check"]["findings"][0]["digest"]


def _change_check12_in_findings_and_applied(doc):
    block = doc["second_source_check"]
    old, fake = _check12_digest(doc), "sha256:" + "b" * 64
    ids = block["applied"][0]["finding_digests"]
    ids[ids.index(old)] = block["findings"][0]["digest"] = fake


def _add_to_corrections(doc):
    doc["corrections"][0]["finding_digests"].append("sha256:" + "a" * 64)


def _reverse_in_corrections(doc):
    doc["corrections"][0]["finding_digests"].reverse()


def _drop_from_corrections(doc):
    doc["corrections"] = []


@pytest.mark.parametrize("order", ["check12_first", "check3_first"])
@pytest.mark.parametrize("change,match", [
    (_change_check12_in_findings_and_applied, "its finding digests do not match the findings and the check-3 flags"),
    (_add_to_corrections, "corrections[0].finding_digests"),
    (_reverse_in_corrections, "its first finding digest is not the record digest of the entry"),
    (_drop_from_corrections, "it is not in the corrections list"),
])
def test_review_r1_2_the_corrections_list_must_agree_with_applied_and_the_findings(
        tmp_path, monkeypatch, order, change, match):
    env = _joined_env_in_order(tmp_path, monkeypatch, order)
    original = env.report()
    rewrite_report(env, change)
    _refuses(env, match)
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))
    result = guard(env)
    assert result.ok, result.errors


@pytest.mark.parametrize("old_value", ["NaN", "sNaN", "Infinity", "-1", "0", "x", None])
def test_review_r1_5_an_old_value_that_is_not_a_finite_positive_price_is_a_guard_error(
        tmp_path, monkeypatch, old_value):
    env = _corrected_env(tmp_path, monkeypatch)

    def change(doc):
        doc["corrections"][0]["old_value"] = old_value
    rewrite_report(env, change)
    _refuses(env, "corrections[0].old_value")


# --- review round 2, point 5: malformed values give guard errors ---------------------------------

def _nested_in_corrections(doc):
    doc["corrections"][0]["finding_digests"].append([])


def _nested_in_applied(doc):
    doc["second_source_check"]["applied"][0]["finding_digests"].append([])


def _list_as_finding_digest(doc):
    doc["second_source_check"]["findings"][0]["digest"] = []


def _oversize_old_value(doc):
    doc["corrections"][0]["old_value"] = "1e1000000"


@pytest.mark.parametrize("change,match", [
    (_nested_in_corrections, "corrections[0].finding_digests"),
    (_nested_in_applied, "applied[0].finding_digests"),
    (_list_as_finding_digest, "findings[0].digest"),
    (_oversize_old_value, "corrections[0].old_value"),
])
def test_review_r2_5_a_malformed_digest_or_an_oversize_old_value_is_a_guard_error(
        tmp_path, monkeypatch, change, match):
    env = _joined_env(tmp_path, monkeypatch)
    original = env.report()
    rewrite_report(env, change)
    _refuses(env, match)
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))
    result = guard(env)
    assert result.ok, result.errors


# --- review round 2, points 2 and 3: visible issues and committed corrections -------------------

def _change_visible(doc):
    doc["visible_issues"][-1]["record_digest"] = "sha256:" + "e" * 64


def _add_visible(doc):
    from copy import deepcopy
    doc["visible_issues"].append(deepcopy(doc["visible_issues"][0]))
    doc["visible_count"] += 1
    doc["visible_issues"][-1]["record_digest"] = "sha256:" + "e" * 64


def _remove_visible(doc):
    doc["visible_issues"] = [v for v in doc["visible_issues"] if v["check"] != 12]
    doc["visible_count"] = len(doc["visible_issues"])


def _change_visible_detail(doc):
    doc["visible_issues"][0]["detail"] = "price_gap open"


@pytest.mark.parametrize("change,match", [
    (_change_visible, "the visible check-12 issues differ from the snapshot"),
    (_add_visible, "the visible check-12 issues differ from the snapshot"),
    (_remove_visible, "the visible check-12 issues differ from the snapshot"),
    (_change_visible_detail, "the visible check-12 issues differ from the snapshot"),
])
def test_review_r2_2_visible_check_12_issues_of_an_unchanged_bar_equal_the_raw_findings(
        tmp_path, monkeypatch, change, match):
    """The reviewer's visible.py: 1 confirmation, so the bar is unchanged and the visible
    issue, the raw finding and the applied entry name the same digest."""
    env = _confirmed_env(tmp_path, monkeypatch)
    original = env.report()
    vis = [v for v in original["visible_issues"] if v["check"] == 12]
    assert [v["record_digest"] for v in vis] == [original["second_source_check"]["findings"][0]["digest"]]
    rewrite_report(env, change)
    assert env.report()["second_source_check"] == original["second_source_check"]
    _refuses(env, match)
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))
    result = guard(env)
    assert result.ok, result.errors


def test_review_r2_2_a_corrected_bar_has_at_most_1_visible_check_12_issue_for_each_field(tmp_path, monkeypatch):
    env = _corrected_env(tmp_path, monkeypatch)
    original = env.report()
    corr = original["corrections"][0]

    def change(doc):
        for k in "ef":
            doc["visible_issues"].append({"check": 12, "symbol": corr["symbol"], "day": corr["day"],
                                          "detail": "price_gap close", "is_flag": True,
                                          "record_digest": "sha256:" + k * 64})
        doc["visible_count"] = len(doc["visible_issues"])
    rewrite_report(env, change)
    _refuses(env, "the visible check-12 issues differ from the snapshot")


def test_review_r2_3_a_correction_with_no_committed_entry_is_refused(tmp_path, monkeypatch):
    """The reviewer's round2.py case: a correction of the next SPY session, whose check-3
    flag is real, with an invented entry digest and no committed correct_fact entry."""
    env = _joined_env(tmp_path, monkeypatch)
    original = env.report()
    res = env.result()
    following = next(i for i in res["raw_report"].issues if i.check == 3 and i.symbol == SYM and i.day > DAY
                     and i.detail.startswith("close-to-close"))
    after = res["delivered"].bar_on(SYM, following.day)

    def change(doc):
        c = doc["corrections"][0]
        doc["corrections"].append(dict(c, day=after.day.isoformat(), old_value=str(after.close),
                                       entry_digest="sha256:" + "a" * 64, record_digest=following.record_digest,
                                       finding_digests=[following.record_digest]))
    rewrite_report(env, change)
    _refuses(env, "it is not a committed correct_fact entry")
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))
    result = guard(env)
    assert result.ok, result.errors


def test_10_2_missing_field_findings_that_name_the_open_confirmation_are_refused(tmp_path, monkeypatch):
    env = _missing_env(tmp_path, monkeypatch)

    def change(doc):
        block = doc["second_source_check"]
        open_entry = next(a for a in block["applied"] if a["field"] == "open")
        for f in block["findings"]:
            f["dispositions"] = [{"entry_digest": open_entry["entry_digest"], "kind": open_entry["kind"]}]
        block["applied"] = [open_entry]
    rewrite_report(env, change)
    result = guard(env)
    assert not result.ok
    assert any("does not match an applied entry" in e or "not applied in the report" in e
               for e in result.errors), result.errors


# --- criterion 16 -------------------------------------------------------------------------------

def test_16_a_changed_private_file_with_its_new_public_hash_fails_the_entry_match(tmp_path, monkeypatch):
    """An item 20 correction with only a check-3 flag. After the acceptance the private
    file changes (another accepted wording) and the public entry names its new hash. The
    record and replacement digests are unchanged, so only the entry digest can catch it."""
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=False)
    digest3 = _check3_digest(env)
    true_close = (bar.close / D("1.30")).quantize(D("0.01"))
    made = correct(env, digest3, SYM, DAY, "close", str(true_close))
    commit(env.repo, "entry")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    assert guard(env).ok
    doc = dict(made["doc"])
    doc["attestation"] = dict(doc["attestation"], share_basis="shares as traded, rechecked")
    new_sha = quotation_file(env.research, doc)
    path = env.prereg_dir / "base-trend-002.resolutions.toml"
    path.write_text(path.read_text().replace(made["quotation_sha"], new_sha))
    commit(env.repo, "changed private file")
    _refuses(env, "correct_fact was not applied at acceptance")


# --- test 40: the schema-8 split notice ------------------------------------------------------

EX = date(2006, 6, 1)
NOTICE = date(2006, 5, 1)
# The passage that gives the first split-adjusted trading date (PR #11 SME round 2).
EFFECTIVE = "Fund shares will begin trading on a split-adjusted basis on June 1, 2006."


class _Bt2SplitSource(Bt2Source):
    """A 1:4 split of SPY on 2006-06-01 with no notice date (check 11 blocks)."""

    def __init__(self, prereg, **kw):
        super().__init__(prereg, **kw)
        self.split = Split("SPY", EX, D(1), D(4), announced_on=None, evidence_kind=None)

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        inv = D(1) / self.split.factor
        return tuple(regular_bar(b.day, b.open * inv, b.high * inv, b.low * inv, b.close * inv,
                                 b.volume, b.vendor_adj_close)
                     if b.day >= EX and b.close is not None else b for b in bars)

    def fetch_events(self, symbol, start, end):
        if symbol == "SPY" and start <= EX <= end:
            return (), (self.split,)
        return (), ()


def _split_env(tmp_path, monkeypatch):
    from tests.support.bt002 import bt2_repo
    repo, research, p = bt2_repo(tmp_path, monkeypatch)
    src = _Bt2SplitSource(p)
    second = write_kibot(research, src, p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(research, p, second)))
    from tests.support.bt002 import Env
    env = Env(repo, research, p, src, monkeypatch)
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=src)
    assert rc == 0, out + err
    res = env.result()
    issues = [i for i in res["report"].issues if i.check == 11 and i.detail.startswith("split not known")]
    assert len(issues) == 1, [(i.check, i.detail) for i in res["report"].issues]
    return env, issues[0], res["history"].splits["SPY"][0]


def _supply(env, issue, split, *, copy, quoted, heading, kind="date_only", notice_time=None,
            effective=EFFECTIVE):
    from datetime import time
    from trada.data.cache import event_content_digest, events_to_rows
    sha = issuer_copy(env.research, copy + EFFECTIVE + "\n")
    completed = replace(split, announced_on=NOTICE, evidence_kind=kind,
                        announced_at=time.fromisoformat(notice_time) if notice_time else None)
    repd = event_content_digest(events_to_rows((), (completed,), ()))
    qsha = quotation_file(env.research, {"schema": "trada/quotation/1", "finding_digest": issue.record_digest,
                                         "field": "split_notice_date",
                                         "notice": {"copy_sha256": sha, "quoted": quoted, "heading": heading,
                                                    "effective_quoted": effective}})
    env.append(entry_toml(kind="supply_missing_fact", record_digest=issue.record_digest,
                          source_url="https://issuer.example/notice",
                          independent_source=f"https://issuer.example/notice 2026-12-12 sha256:{sha}",
                          reviewer="qa", replacement_digest=repd, author="irbux",
                          announced_on=NOTICE.isoformat(), announcement_evidence_kind=kind,
                          announcement_time=notice_time, quotation_sha256=qsha))
    return quoted


def test_40_a_date_only_notice_with_its_quotation_in_the_private_file_passes(tmp_path, monkeypatch):
    env, issue, split = _split_env(tmp_path, monkeypatch)
    quoted = _supply(env, issue, split, heading="Split announcement\n",
                     copy=f"Split announcement\nThe fund announces a 4-for-1 split on {NOTICE.isoformat()}.\n",
                     quoted=f"The fund announces a 4-for-1 split on {NOTICE.isoformat()}.")
    commit(env.repo, "supply")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    result = guard(env)
    assert result.ok, result.errors
    public = (env.prereg_dir / "base-trend-002.resolutions.toml").read_text()
    assert quoted not in public and "quoted" not in public
    assert env.report()["supplies"][0]["entry_digest"]


def test_40_a_timed_notice_whose_copy_does_not_state_the_time_is_refused(tmp_path, monkeypatch):
    env, issue, split = _split_env(tmp_path, monkeypatch)
    _supply(env, issue, split, heading="Split announcement\n", kind="date_time", notice_time="09:00",
            copy=f"Split announcement\nThe fund announces a 4-for-1 split on {NOTICE.isoformat()}.\n",
            quoted=f"The fund announces a 4-for-1 split on {NOTICE.isoformat()}.")
    rc, out, _ = env.check()
    assert rc == 64
    assert "exactly one US Eastern notice time" in out


def test_item_a_a_quoted_prospectus_date_cannot_prove_a_split_notice_date(tmp_path, monkeypatch):
    env, issue, split = _split_env(tmp_path, monkeypatch)
    _supply(env, issue, split, heading="Prospectus dated ",
            copy=f"Prospectus dated {NOTICE.isoformat()} for the fund. Split notice follows.\n",
            quoted=NOTICE.isoformat())
    rc, out, _ = env.check()
    assert rc == 64
    assert "does not name a split notice" in out or "names another document" in out


def test_40_a_schema_8_supply_with_no_private_file_is_refused(tmp_path, monkeypatch):
    env, issue, split = _split_env(tmp_path, monkeypatch)
    from trada.data.cache import event_content_digest, events_to_rows
    sha = issuer_copy(env.research, f"Split announcement {NOTICE.isoformat()}")
    completed = replace(split, announced_on=NOTICE, evidence_kind="date_only")
    env.append(entry_toml(kind="supply_missing_fact", record_digest=issue.record_digest,
                          source_url="https://issuer.example/notice",
                          independent_source=f"https://issuer.example/notice 2026-12-12 sha256:{sha}",
                          reviewer="qa", replacement_digest=event_content_digest(events_to_rows((), (completed,), ())),
                          author="irbux", announced_on=NOTICE.isoformat(),
                          announcement_evidence_kind="date_only", quotation_sha256="d" * 64))
    rc, out, _ = env.check()
    assert rc == 64 and "the private quotation file is missing" in out


# --- test 31 and guard check 5: a priceless bar with no Kibot row ----------------------------

def _priceless_report(tmp_path: Path, missing_findings: int, *, fixed_close: D = D("23.34")) -> list[str]:
    from tests.support.bt002 import PREREG, required_symbols
    from trada.data.bars import Bar
    from trada.prereg import load_registration
    p = load_registration(PREREG / "base-trend-002.toml")
    symbols = required_symbols(p)
    bars = {s: (regular_bar(DAY, D(10), D(11), D(9), D(10), D(1), D(10)),) for s in symbols}
    bars[SYM] = (Bar(DAY, "no_trade", volume=D(0)),)
    bars[FIXED_SYMBOL] = bars[FIXED_SYMBOL] + (regular_bar(FIXED_DAY, D("23"), D("24"), D("23"),
                                                           fixed_close, D(1), fixed_close),)
    hist = History(calendar=CAL, start=DAY, bars=bars)
    acc = p.acceptance
    counts = {}
    for s in symbols:
        years = {"2006": {"regular": 1, "no_trade": 0, "no_eligible_price": 0, "in_band": 2,
                          "price_gap": 0, "missing_kibot_bar": 0, "vendor_bar_without_price": 0}}
        if s == FIXED_SYMBOL:
            years["2008"] = dict(years["2006"])
        counts[s] = years
    counts[SYM]["2006"] = {"regular": 0, "no_trade": 1, "no_eligible_price": 0, "in_band": 0,
                           "price_gap": 0, "missing_kibot_bar": missing_findings,
                           "vendor_bar_without_price": 0}
    findings = [{"digest": f"sha256:{k}" + "0" * 63, "symbol": SYM, "session": DAY.isoformat(),
                 "field": field, "reason": "missing_kibot_bar", "record_digest": bar_digest(bars[SYM][0]), "dispositions": []}
                for k, field in enumerate(("open", "close")[:missing_findings])]
    vintage = type("V", (), {"snapshot_digest": "sha256:" + "0" * 64, "scope": "train-1", "source": "eodhd",
                             "plan": "EOD Historical Data: All World"})()
    doc = {"schema": "trada/acceptance/3", "passing": True, "snapshot_digest": "sha256:" + "0" * 64, "scope": "train-1",
           "source": "eodhd", "plan": vintage.plan, "vendor_hosts": ["eodhd.com"],
           "fixed_close": {"symbol": "EEM", "session": "2008-10-28", "value": "23.34", "outcome": "as_delivered"},
           "second_source_check": {
               "rule": {"second_source": acc["second_source"], "fields": list(acc["second_source_fields"]),
                        "gross_error_limit_bps": str(acc["gross_error_limit_bps"]),
                        "scope": acc["second_source_scope"],
                        "missing_second_source_bar": acc["missing_second_source_bar"]},
               "inputs": {s: {} for s in symbols}, "counts": counts, "findings": findings, "applied": []},
           "corrections": []}
    from trada.research.guard import BoundBar, Digest, _Schema3Report, _schema8_report_errors, read_accepted_report
    doc.update(registration={"id": p.id, "sha256": p.sha256}, supplies=[], visible_issues=[], visible_count=0)
    path = tmp_path / "report.json"
    path.write_text(json.dumps(doc))
    report = read_accepted_report(path, schema8=True)
    assert isinstance(report, _Schema3Report)
    bound = (BoundBar(SYM, DAY, Digest(bar_digest(bars[SYM][0])), None),)
    return _schema8_report_errors(report, p, vintage, {"source": "eodhd", "plan": vintage.plan}, hist, (), bound)


def test_31_guard_check_5_refuses_a_priceless_bar_with_fewer_than_2_missing_field_findings(tmp_path: Path) -> None:
    errors = _priceless_report(tmp_path, 1)
    assert "the field counts of SPY 2006 do not reconcile with the snapshot" in errors


def test_31_guard_check_5_reconciles_a_priceless_bar_with_2_missing_field_findings(tmp_path: Path) -> None:
    errors = _priceless_report(tmp_path, 2)
    assert not any("reconcile" in e for e in errors), errors
    # The findings still have no disposition, so the guard refuses them (check 6).
    assert any("it needs exactly 1 disposition" in e for e in errors)


# --- criterion 14 on the item 20 route ----------------------------------------------------------

def test_14_item_20_route_refuses_another_replacement_than_the_2_sources_state(tmp_path, monkeypatch):
    from tests.support.bt002 import bar_digest
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=False)
    digest3 = _check3_digest(env)
    true_close = (bar.close / D("1.30")).quantize(D("0.01"))
    other = true_close + D("0.01")
    assert bar.low <= other <= bar.high
    correct(env, digest3, SYM, DAY, "close", str(true_close), quoted_values=(str(true_close), str(true_close)),
            doc_over={"replacement": str(other)}, replacement=bar_digest(replace(bar, close=other)))
    rc, out, _ = env.check()
    assert rc == 64
    assert "the quotation does not state the replacement to the cent" in out


def test_no_change_requires_confirmation(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def cents(bar: Bar) -> Bar:
        assert bar.close is not None
        price = bar.close.quantize(D("0.01"))
        return replace(bar, close=price, vendor_adj_close=price)

    env = _gap_env(tmp_path, monkeypatch, source_changes={(SYM, DAY): cents})
    gap, = env.findings(reason="price_gap")
    bar = env.bar(SYM, DAY)
    correct(env, gap.record_digest, SYM, DAY, "close", str(bar.close))
    commit(env.repo, "correct at the delivered close")
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert "confirm_reported_value" in out
    assert not (env.research / "snapshots/vintage-1").exists()


@pytest.mark.parametrize("field,match", [
    ("record_digest", "corrections[0].record_digest"),
    ("entry_digest", "dispositions[0].entry_digest"),
    ("session", "findings[0].session"),
], ids=["correction", "disposition", "session"])
def test_review_r3_list_in_report_key_returns_guard_error(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str, match: str) -> None:
    env = _joined_env(tmp_path, monkeypatch)

    def change(doc: dict[str, object]) -> None:
        corrections = doc["corrections"]
        block = doc["second_source_check"]
        assert isinstance(corrections, list) and isinstance(block, dict)
        finding = block["findings"][0]
        targets = {"record_digest": corrections[0], "entry_digest": finding["dispositions"][0], "session": finding}
        targets[field][field] = []

    rewrite_report(env, change)
    _refuses(env, match)


def _small_correction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str) -> Env:
    factor = D("0.95")
    env = _gap_env(tmp_path, monkeypatch, open_factor=factor if field == "open" else D(1),
                   close_factor=factor if field == "close" else D(1))
    gap, = env.findings(reason="price_gap")
    bar = env.bar(SYM, DAY)
    price = getattr(bar, field).quantize(D(".01")) - D(".01")
    correct(env, gap.record_digest, SYM, DAY, field, str(price))
    commit(env.repo, "correct one price")
    accept(env)
    assert guard(env).ok
    return env


@pytest.fixture(scope="module", params=["open", "close"])
def accepted_correction(tmp_path_factory: pytest.TempPathFactory, request: pytest.FixtureRequest) -> Iterator[Env]:
    with pytest.MonkeyPatch.context() as patch:
        yield _small_correction(tmp_path_factory.mktemp("correction"), patch, request.param)


@pytest.mark.parametrize("key,value", [
    ("old_value", 1.25), ("record_digest", 2.5), ("old_value", "1e300000000"),
    ("old_value", "1e1000000"), ("old_value", "+1"), ("old_value", "01.5"),
    ("old_value", "1."), ("old_value", "1." + "1" * 19),
    ("record_digest", "sha256:" + "A" * 64), ("record_digest", "sha256:" + "a" * 63),
    ("record_digest", "a" * 64), ("duplicate", None),
])
def test_malformed_correction_before_hash(accepted_correction: Env, key: str, value: object) -> None:
    import resource

    env = accepted_correction
    path = env.research / "snapshots/vintage-1/report.json"
    doc = env.report()
    if key == "duplicate":
        text = json.dumps(doc).replace('"old_value":', '"old_value": "1", "old_value":', 1)
    else:
        doc["corrections"][0][key] = value
        text = json.dumps(doc)
    original = path.read_bytes()
    limits = resource.getrlimit(resource.RLIMIT_AS)
    path.chmod(0o644)
    try:
        path.write_text(text)
        if value in ("1e300000000", "1e1000000"):
            resource.setrlimit(resource.RLIMIT_AS, (256 * 1024 * 1024, limits[1]))
        result = guard(env)
    finally:
        resource.setrlimit(resource.RLIMIT_AS, limits)
        path.write_bytes(original)
        path.chmod(0o444)
    assert not result.ok
    name = "old_value" if key == "duplicate" else key
    assert any(f"corrections[0].{name}" in error for error in result.errors), result.errors


@pytest.mark.parametrize("suffix", ["", "0"])
def test_rewritten_old_price_equals_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str) -> None:
    env = _small_correction(tmp_path, monkeypatch, "close")
    new = env.report()["corrections"][0]["new_value"]
    rewrite_report(env, lambda doc: doc["corrections"][0].update(old_value=new + suffix))
    _refuses(env, "old_value")


@pytest.mark.parametrize("change_visible", [False, True])
def test_finding_binds_delivered_precision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          change_visible: bool) -> None:
    env = _small_correction(tmp_path, monkeypatch, "close")
    original = env.report()
    assert original["visible_issues"][0]["check"] == 12
    old = original["corrections"][0]["old_value"]
    assert "." in old
    rewrite_report(env, lambda doc: doc["corrections"][0].update(old_value=old + "0"))
    if change_visible:
        rewrite_report(env, _change_visible)
    _refuses(env, "delivered bar")


@pytest.mark.parametrize("fixture", ["joined", "confirmed"])
def test_added_visible_check3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fixture: str) -> None:
    env = (_joined_env if fixture == "joined" else _confirmed_env)(tmp_path, monkeypatch)
    original = env.report()
    issue = dict(check=3, symbol=SYM, day=DAY.isoformat(), detail="close-to-close change",
                 is_flag=True, record_digest="sha256:" + "e" * 64)
    rewrite_report(env, lambda doc: doc.update(visible_issues=[*doc["visible_issues"], issue],
                                               visible_count=doc["visible_count"] + 1))
    _refuses(env, "visible check-3")
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))
    assert guard(env).ok


def test_changed_or_missing_visible_check3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def jump(bar: Bar) -> Bar:
        assert bar.close is not None
        price = (bar.close * D("1.30")).quantize(D(".01"))
        return replace(bar, close=price, high=price, vendor_adj_close=price)

    day = date(2011, 2, 1)
    env = _gap_env(tmp_path, monkeypatch, day=day, source_changes={(SYM, day): jump})
    gap, = env.findings(reason="price_gap")
    correct(env, gap.record_digest, SYM, day, "close", str(env.bar(SYM, day).close - D(".01")))
    commit(env.repo, "correct the last close")
    accept(env)
    original = env.report()
    assert guard(env).ok
    issues = original["visible_issues"]
    index, = [i for i, issue in enumerate(issues) if issue["check"] == 3]
    rewrite_report(env, lambda doc: doc["visible_issues"][index].update(record_digest="sha256:" + "c" * 64))
    _refuses(env, "visible check-3")
    rewrite_report(env, lambda doc: doc.update(visible_issues=issues[:index] + issues[index + 1:],
                                               visible_count=len(issues) - 1))
    _refuses(env, "visible check-3")
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))
    assert guard(env).ok


def test_report_price_limits() -> None:
    from trada.data.quality import parse_report_price
    for value in ("0.000000000000000001", "9999999999.999999999999999999", "1.00"):
        assert format(parse_report_price(value), "f") == value
    for value in ("0.0", "10000000000", " 1", "1\n", "１", "1e2", "0.0000000000000000001"):
        with pytest.raises(ValueError):
            parse_report_price(value)


def test_report_rejects_invalid_json_and_types(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from trada.research.guard import GuardError, read_accepted_report
    env = _confirmed_env(tmp_path, monkeypatch)
    path = tmp_path / "report.json"
    doc = env.report()
    for data in (b"\xff", b"{", b"[" * 2000 + b"]" * 2000,
                 *(json.dumps(dict(doc, extra=value)).encode() for value in (float("nan"), float("inf"), 0.5))):
        path.write_bytes(data)
        with pytest.raises(GuardError):
            read_accepted_report(path, schema8=True)
    for key, value in (("visible_count", True), ("passing", 1), ("visible_count", 0),
                       ("registration", {"id": "x", "sha256": "sha256:" + "0" * 64})):
        path.write_text(json.dumps(dict(doc, **{key: value})))
        with pytest.raises(GuardError, match=key):
            read_accepted_report(path, schema8=True)


def test_new_price_must_equal_snapshot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _corrected_env(tmp_path, monkeypatch)
    rewrite_report(env, lambda doc: doc["corrections"][0].update(new_value="1.23"))
    _refuses(env, "corrections[0].new_value")


def test_corrected_visible_issue_cannot_reuse_raw_digest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _small_correction(tmp_path, monkeypatch, "open")
    raw = env.report()["second_source_check"]["findings"][0]["digest"]
    rewrite_report(env, lambda doc: doc["visible_issues"][0].update(record_digest=raw))
    _refuses(env, "the visible check-12 issues differ from the snapshot")


def test_guard_accepts_passing_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = passing_env(tmp_path, monkeypatch)
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


@pytest.mark.parametrize("with_correction", [False, True])
def test_delivered_price_outside_report_precision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_correction: bool
) -> None:
    from trada.data.quality import REASON_PRICE_GAP, second_source_finding

    def precise(bar: Bar) -> Bar:
        assert bar.close is not None
        return replace(bar, close=bar.close.quantize(D("1e-19")))

    env = passing_env(tmp_path, monkeypatch, fetch=False, source_kwargs={"changes": {(SYM, DAY): precise}})
    bar = env.src.fetch_bars(SYM, DAY, DAY)[0]
    assert bar.open is not None and bar.close is not None
    kibot_open = bar.open.quantize(D("0.01"))
    kibot_close = (bar.close * D("0.95")).quantize(D("0.01"))
    second = write_kibot(env.research, env.src, env.p, changes={SYM: {DAY: (kibot_open, kibot_close)}})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    if with_correction:
        gap = second_source_finding(SYM, bar, "close", REASON_PRICE_GAP, str(kibot_close))
        new = bar.close.quantize(D(".01")) - D(".01")
        correct(env, gap.record_digest, SYM, DAY, "close", str(new), bar=bar)
        commit(env.repo, "correct a price with 19 decimal places")
    rc_bars, out_bars, err_bars = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc_bars == 0, out_bars + err_bars
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64 and "delivered price" in out, out
    assert not (env.research / "snapshots/vintage-1").exists()
