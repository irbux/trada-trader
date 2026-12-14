"""Fixes of PR #11 review round 1 at e5714da.

Reviewer report trada-0004-pr11-review-e5714da.md and SME report
trada-0004-pr11-sme-e5714da.md:

1. Blocker: the heading and the notice quotation are 1 passage (reviewer 1, SME 1).
2. A refused preview prints the raw digests of a surviving check-12 finding, and each raw
   finding needs exactly 1 disposition before a snapshot (reviewer 3, SME 8).
3. The report does not depend on the order of the corrections (reviewer 4, SME 9).
4. A schema-8 run records the source and the plan (reviewer 5, SME 3).
5. 1 half-up rule for confirmations and corrections (SME 11).
9 of the 13 tests fail on e5714da. The other 4 are controls that pass on both heads: the
supplement date, the prospectus heading, the half-up confirmation and the valid open
correction of test 35. The issuer text is invented; it has the form of the archived
notice (a supplement dated on 1 day to a prospectus dated on another day).
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal as D

import pytest

import trada_fetch
from tests.support.bt002 import (accept, bar_digest, commit, confirm, correct, entry_toml, git, guard,
                                 issuer_copy, quotation_file)
from tests.test_bt002_guard import _split_env
from tests.test_bt002_quotations import DAY, SYM, _gap_env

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


def test_1_the_supplement_date_passes_preview_snapshot_and_guard(tmp_path, monkeypatch):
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
def test_1_a_prospectus_or_record_date_is_refused_by_preview_snapshot_and_guard(tmp_path, monkeypatch, case):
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


# --- 2. raw digests in the refusal and exactly 1 disposition -------------------------------

def _two_gaps(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("1.05"))
    found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
    bar = env.bar(SYM, DAY)
    new = max(min((bar.close * D("0.95")).quantize(D("0.01")), bar.high), bar.low)
    correct(env, found["close"].record_digest, SYM, DAY, "close", str(new))
    return env, found, bar


def test_2_the_refusal_prints_the_raw_digests_after_a_correction_of_the_other_field(tmp_path, monkeypatch):
    env, found, bar = _two_gaps(tmp_path, monkeypatch)
    rc, out, _ = env.check()
    assert rc == 64
    line = next(x for x in out.splitlines() if "field open" in x)
    assert f"record {found['open'].record_digest}" in line
    assert f"unchanged {bar_digest(bar)}" in line
    # The entry made from the printed digests passes preview, snapshot and guard.
    confirm(env, found["open"])
    commit(env.repo, "entries")
    rc, out, _ = env.check()
    assert rc == 0, out
    accept(env)
    assert guard(env).ok


def test_2_a_confirmation_of_the_final_row_digest_is_refused_before_the_snapshot(tmp_path, monkeypatch):
    env, found, bar = _two_gaps(tmp_path, monkeypatch)
    res = env.result()
    final = next(i for i in res["report"].issues if i.check == 12 and i.inputs["field"] == "open")
    assert final.record_digest != found["open"].record_digest
    confirm(env, final, replacement=bar_digest(res["history"].bar_on(SYM, DAY)))
    for run in (env.check, env.snapshot):
        rc, out, _ = run()
        assert rc == 64, out
        assert f"record {found['open'].record_digest}" in out
    assert not (env.research / "snapshots" / "vintage-1").exists()


# --- 3. the report does not depend on the order of the corrections -----------------------------

def test_3_2_corrections_give_the_same_report_in_both_file_orders(tmp_path, monkeypatch):
    """Compares 3 report blocks (corrections, second_source_check, fixed_close), not the
    full report."""
    reports = []
    for order in ("open_first", "close_first"):
        env = _gap_env(tmp_path / order, monkeypatch, open_factor=D("0.98"), close_factor=D("0.98"))
        found = {i.inputs["field"]: i for i in env.findings(reason="price_gap")}
        bar = env.bar(SYM, DAY)
        steps = [(f, max(min((getattr(bar, f) * D("0.98")).quantize(D("0.01")), bar.high), bar.low))
                 for f in ("open", "close")]
        if order == "close_first":
            steps.reverse()
        for field, value in steps:
            correct(env, found[field].record_digest, SYM, DAY, field, str(value))
        commit(env.repo, "entries")
        accept(env)
        doc = env.report()
        reports.append((doc["corrections"], doc["second_source_check"], doc["fixed_close"]))
    for (a, b) in zip(*reports):
        # The reviewer and the private copies differ only in the saved-copy hashes,
        # which are equal here because the copies are equal.
        assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    assert [c["field"] for c in reports[0][0]] == ["close", "open"]


# --- 4. the source and the plan of a schema-8 run ------------------------------------------------

def test_28_a_guarded_schema_8_run_records_the_source_and_the_plan(tmp_path, monkeypatch, capsys):
    from tests.support.bt002 import passing_env
    from tests.test_prb_round4_final import _guarded
    env = passing_env(tmp_path, monkeypatch)
    accept(env)
    monkeypatch.setenv("TRADA_CODE_COMMIT", git(env.repo, "rev-parse", "HEAD"))
    code, out, err, _ = _guarded(env.repo, monkeypatch, capsys, variant="1",
                                 reg=env.prereg_dir / "base-trend-002.toml")
    assert code == 0, err
    doc = json.loads(out)
    for part in (doc, doc["identity"]):
        assert (part["source"], part["plan"]) == ("eodhd", "EOD Historical Data: All World")
    assert set(doc["identity"]["series_sources"].values()) == {"eodhd"}


# --- 5. 1 half-up rule ---------------------------------------------------------------------------

def test_5_to_cent_is_half_up_in_any_decimal_context():
    import decimal
    from trada.data.quality import to_cent
    with decimal.localcontext() as ctx:
        ctx.rounding = decimal.ROUND_HALF_EVEN
        assert to_cent(D("23.345")) == D("23.35")
        assert to_cent(D("23.355")) == D("23.36")
        assert to_cent(D("23.3449")) == D("23.34")


def _odd_cent(value):
    cent = value.quantize(D("0.01"))
    return cent if int(cent * 100) % 2 else cent + D("0.01")


def test_5_a_correction_quotation_a_half_cent_below_rounds_half_up(tmp_path, monkeypatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("0.98"), close_factor=D("1"))
    finding = env.findings(reason="price_gap", field="open")[0]
    bar = env.bar(SYM, DAY)
    new = _odd_cent(max(min(bar.open * D("0.98"), bar.high - D("0.02")), bar.low + D("0.02")))
    half = str(new - D("0.005"))  # half-even gives new - 0.01; half-up gives new
    correct(env, finding.record_digest, SYM, DAY, "open", str(new), quoted_values=(half, half))
    rc, out, _ = env.check()
    assert rc == 0, out


def test_5_a_confirmation_quotation_a_half_cent_below_rounds_half_up(tmp_path, monkeypatch):
    def odd_close(b):
        c = _odd_cent(b.close)
        return replace(b, close=c, high=max(b.high, c), low=min(b.low, c), vendor_adj_close=c)
    env = _gap_env(tmp_path, monkeypatch, source_changes={(SYM, DAY): odd_close})
    finding = env.findings(reason="price_gap", field="close")[0]
    bar = env.bar(SYM, DAY)
    half = str(bar.close - D("0.005"))
    confirm(env, finding, copy_text=f"Date | Close\n{DAY} | {half}\n", quoted=half)
    rc, out, _ = env.check()
    assert rc == 0, out


# --- nit 6: test 35 with a valid open correction on a bar with a check-3 flag ----------------

def test_35_a_valid_open_correction_applies_and_the_check_3_flag_stays_blocking(tmp_path, monkeypatch):
    """The bar has a check-3 large move (the close) and a measured open gap. A valid open
    correction clears the open finding; the check-3 flag of the bar stays blocking."""
    from tests.support.bt002 import capture, passing_env, write_evidence, write_kibot

    def jump(b):
        c = (b.close * D("1.30")).quantize(D("0.0001"))
        return replace(b, close=c, high=max(b.high, c), low=(b.low * D("0.90")).quantize(D("0.0001")),
                       vendor_adj_close=c)
    env = passing_env(tmp_path, monkeypatch, fetch=False, source_kwargs={"changes": {(SYM, DAY): jump}})
    bar = env.src.fetch_bars(SYM, DAY, DAY)[0]
    true_open = (bar.open * D("0.95")).quantize(D("0.01"))
    assert bar.low <= true_open <= bar.high
    second = write_kibot(env.research, env.src, env.p, changes={SYM: {DAY: (true_open, bar.close)}})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err
    res = env.result()
    flags3 = [i for i in res["raw_report"].issues if i.check == 3 and i.symbol == SYM and i.day == DAY]
    gap = env.findings(reason="price_gap", symbol=SYM, field="open")
    assert flags3 and len(gap) == 1
    correct(env, gap[0].record_digest, SYM, DAY, "open", str(true_open))
    rc, out, _ = env.check()
    assert rc == 64
    assert f"{SYM} {DAY} check 3" in out
    assert "field open" not in out and "refused: resolution" not in out
    final = env.result()["history"].bar_on(SYM, DAY)
    assert final.open == true_open
