"""Ledger binding of accepted findings for schema-8 vintages (trada-0012 part B)."""

from __future__ import annotations

import builtins
import csv
import io
import json
import logging
import os
from collections.abc import Callable
from copy import deepcopy
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada.cli as cli
import trada_fetch
from trada.canonical import canonical_dumps, decimal_str, hash_canonical
from trada.config import load_limits, SizingConfig
from trada.data.bars import Bar, regular_bar
from trada.data.cache import PinnedReader
from trada.data.quality import (
    check_second_source,
    large_move_flags,
    parse_report_price,
    REASON_PRICE_GAP,
    second_source_bar_findings,
    second_source_finding,
)
from trada.journal import GENESIS_HASH, record_hash
from trada.research.guard import authorize_real_run
from trada.research.ledger import Ledger

from tests.support.bt002 import (
    _five_env,
    _supplies,
    accept,
    bar_digest,
    capture,
    commit,
    confirm,
    correct,
    FIXED_DAY,
    FIXED_SYMBOL,
    git,
    guard,
    passing_env,
    PKG,
    REPO,
    rewrite_bound_bars,
    rewrite_report,
    sha,
    write_evidence,
    write_kibot,
)
from tests.test_bt002_guard import (
    _confirmed_env,
    _corrected_env,
    _joined_env,
    _joined_env_in_order,
    _missing_env,
    _small_correction,
)
from tests.test_bt002_quotations import _check3_digest, _gap_env, _move_env, DAY, SYM


def _accepted_receipt(env) -> dict:
    ledger = env.research / "ledger" / "run-ledger.jsonl"
    recs = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
    return [r for r in recs if r["type"] == "vintage_accepted"][-1]


def _restore(env, original: dict) -> None:
    rewrite_report(env, lambda doc: (doc.clear(), doc.update(original)))


def _rewrite_ledger_records(env, mutate) -> None:
    ledger = env.research / "ledger" / "run-ledger.jsonl"
    lines = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
    mutate(lines)
    prev = GENESIS_HASH
    out = []
    for rec in lines:
        rec["prev_hash"] = prev
        body = {k: v for k, v in rec.items() if k != "hash"}
        rec["hash"] = record_hash(body)
        prev = rec["hash"]
        out.append(canonical_dumps(rec))
    ledger.write_text("\n".join(out) + "\n")


def _two_field_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _gap_env(tmp_path, monkeypatch, open_factor=D("0.95"), close_factor=D("0.95"))
    bar = env.bar(SYM, DAY)
    for finding in env.findings(reason="price_gap"):
        field = finding.inputs["field"]
        new_val = getattr(bar, field).quantize(D("0.01")) - D("0.01")
        correct(env, finding.record_digest, SYM, DAY, field, str(new_val))
    commit(env.repo, "two-field correction")
    accept(env)
    return env


def _check3_only_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env, bar = _move_env(tmp_path, monkeypatch, close_gap=False)
    digest3 = _check3_digest(env)
    true_close = (bar.close / D("1.30")).quantize(D("0.01"))
    correct(env, digest3, SYM, DAY, "close", str(true_close))
    commit(env.repo, "check3-only correction")
    accept(env)
    return env


def _five_supplies_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env, issues, splits = _five_env(tmp_path, monkeypatch)
    env.append(_supplies(env, issues, splits))
    commit(env.repo, "supplies")
    accept(env)
    return env


def _fixed_close_corrected_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = passing_env(tmp_path, monkeypatch, source_kwargs={"fixed_close": D("24.24")}, fetch=False)
    bar = env.src.fetch_bars(FIXED_SYMBOL, FIXED_DAY, FIXED_DAY)[0]
    second = write_kibot(env.research, env.src, env.p, changes={FIXED_SYMBOL: {FIXED_DAY: (bar.open, D("23.24"))}})
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err
    gap, = env.findings(reason="price_gap", symbol=FIXED_SYMBOL, field="close")
    correct(env, gap.record_digest, FIXED_SYMBOL, FIXED_DAY, "close", "23.34")
    commit(env.repo, "correct fixed close")
    accept(env)
    return env


def _last_session_check3_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def jump(bar: Bar) -> Bar:
        assert bar.close is not None
        price = (bar.close * D("1.30")).quantize(D(".01"))
        return replace(bar, close=price, high=price, vendor_adj_close=price)

    day = date(2011, 2, 1)
    env = _gap_env(tmp_path, monkeypatch, day=day, source_changes={(SYM, day): jump})
    gap, = env.findings(reason="price_gap")
    correct(env, gap.record_digest, SYM, day, "close", str(env.bar(SYM, day).close - D(".01")))
    commit(env.repo, "correct last close")
    accept(env)
    return env


def _two_day_confirmed_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    day2 = date(2006, 7, 13)
    env = passing_env(tmp_path, monkeypatch, fetch=False)
    b1 = env.src.fetch_bars(SYM, DAY, DAY)[0]
    b2 = env.src.fetch_bars(SYM, day2, day2)[0]
    second = write_kibot(
        env.research, env.src, env.p,
        changes={
            SYM: {
                DAY: (b1.open, (b1.close * D("0.95")).quantize(D("0.01"))),
                day2: (b2.open, (b2.close * D("0.95")).quantize(D("0.01"))),
            }
        },
    )
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err
    for finding in env.findings(reason="price_gap"):
        confirm(env, finding)
    commit(env.repo, "two confirmed")
    accept(env)
    assert guard(env).ok
    return env


@pytest.mark.parametrize("name,expected_rows", [
    ("passing", 0),
    ("confirmed", 1),
    ("missing", 1),
    ("corrected", 1),
    ("joined_check12_first", 1),
    ("joined_check3_first", 1),
    ("small_open", 1),
    ("small_close", 1),
    ("check3_only", 1),
    ("five_supplies", 0),
    ("two_field", 1),
])
def test_t1_genuine_fixtures_bind_bars_without_opening_second_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, expected_rows: int
) -> None:
    if name == "passing":
        env = passing_env(tmp_path, monkeypatch)
        accept(env)
    elif name == "confirmed":
        env = _confirmed_env(tmp_path, monkeypatch)
    elif name == "missing":
        env = _missing_env(tmp_path, monkeypatch)
    elif name == "corrected":
        env = _corrected_env(tmp_path, monkeypatch)
    elif name == "joined_check12_first":
        env = _joined_env_in_order(tmp_path, monkeypatch, "check12_first")
    elif name == "joined_check3_first":
        env = _joined_env_in_order(tmp_path, monkeypatch, "check3_first")
    elif name == "small_open":
        env = _small_correction(tmp_path, monkeypatch, "open")
    elif name == "small_close":
        env = _small_correction(tmp_path, monkeypatch, "close")
    elif name == "check3_only":
        env = _check3_only_env(tmp_path, monkeypatch)
    elif name == "five_supplies":
        env = _five_supplies_env(tmp_path, monkeypatch)
    elif name == "two_field":
        env = _two_field_env(tmp_path, monkeypatch)
    else:
        raise AssertionError(name)

    receipt = _accepted_receipt(env)
    assert "bound_bars" in receipt["data"], "vintage_accepted must carry bound_bars"
    rows = receipt["data"]["bound_bars"]
    assert len(rows) == expected_rows
    if name == "missing":
        assert rows[0]["second_source"] is None
    if name == "check3_only":
        assert env.report()["second_source_check"]["applied"] == []

    second_dir = (env.research / "acceptance" / "second-source").resolve()
    real_builtins_open = builtins.open
    real_io_open = io.open
    real_path_open = Path.open
    real_path_read_bytes = Path.read_bytes

    def _forbid_second_source(file: object) -> None:
        if isinstance(file, (str, os.PathLike)):
            resolved = Path(file).resolve()
            if second_dir == resolved or second_dir in resolved.parents:
                raise AssertionError(f"guard opened second-source file {resolved}")

    def guarded_builtins_open(file, *args, **kwargs):
        _forbid_second_source(file)
        return real_builtins_open(file, *args, **kwargs)

    def guarded_io_open(file, *args, **kwargs):
        _forbid_second_source(file)
        return real_io_open(file, *args, **kwargs)

    def guarded_path_open(self: Path, *args, **kwargs):
        _forbid_second_source(self)
        return real_path_open(self, *args, **kwargs)

    def guarded_path_read_bytes(self: Path) -> bytes:
        _forbid_second_source(self)
        return real_path_read_bytes(self)

    monkeypatch.setattr(builtins, "open", guarded_builtins_open)
    monkeypatch.setattr(io, "open", guarded_io_open)
    monkeypatch.setattr(Path, "open", guarded_path_open)
    monkeypatch.setattr(Path, "read_bytes", guarded_path_read_bytes)

    probe = second_dir / f"{SYM}.csv"
    assert probe.is_file()
    with pytest.raises(AssertionError, match="guard opened second-source file"):
        probe.read_bytes()
    with pytest.raises(AssertionError, match="guard opened second-source file"):
        with probe.open("rb"):
            pass
    with pytest.raises(AssertionError, match="guard opened second-source file"):
        with io.open(probe, "rb"):
            pass
    with pytest.raises(AssertionError, match="guard opened second-source file"):
        with open(probe, "rb"):
            pass

    result = guard(env)
    assert result.ok, result.errors


def test_risk4_verify_correct_facts_join_equals_guard_large_move_flags(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    day1 = DAY
    day2 = date(2006, 7, 13)

    def jump_day1(bar: Bar) -> Bar:
        assert bar.close is not None and bar.high is not None
        c = (bar.close * D("1.30")).quantize(D("0.0001"))
        return replace(bar, close=c, high=max(bar.high, c), vendor_adj_close=c)

    def bump_day2(bar: Bar) -> Bar:
        assert bar.close is not None and bar.low is not None
        c = (bar.close * D("0.98")).quantize(D("0.0001"))
        return replace(bar, close=c, low=min(bar.low, c), vendor_adj_close=c)

    env = passing_env(
        tmp_path, monkeypatch, fetch=False,
        source_kwargs={"changes": {(SYM, day1): jump_day1, (SYM, day2): bump_day2}},
    )
    b1 = env.src.fetch_bars(SYM, day1, day1)[0]
    b2 = env.src.fetch_bars(SYM, day2, day2)[0]
    true1 = (b1.close / D("1.30")).quantize(D("0.01"))
    true2 = (b2.close / D("0.98")).quantize(D("0.01"))
    second = write_kibot(
        env.research, env.src, env.p,
        changes={SYM: {day1: (b1.open, true1), day2: (b2.open, true2)}},
    )
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err

    res = env.result()
    delivered = res["delivered"]
    raw_check3 = {
        (i.symbol, i.day): i.record_digest
        for i in res["raw_report"].issues
        if i.is_flag and i.check == 3 and i.detail.startswith("close-to-close change")
    }
    guard_check3 = {
        (SYM, i.day): i.record_digest
        for i in large_move_flags(SYM, delivered.bars_of(SYM), delivered.splits.get(SYM, ()), env.p.quality)
    }
    assert raw_check3 == guard_check3
    assert (SYM, day1) in raw_check3 and (SYM, day2) in raw_check3

    gap1, = [i for i in env.findings(reason="price_gap", symbol=SYM, field="close") if i.day == day1]
    gap2, = [i for i in env.findings(reason="price_gap", symbol=SYM, field="close") if i.day == day2]
    correct(env, gap1.record_digest, SYM, day1, "close", str(true1))
    correct(env, gap2.record_digest, SYM, day2, "close", str(true2))
    commit(env.repo, "two consecutive close corrections")
    accept(env)
    result = guard(env)
    assert result.ok, result.errors


@pytest.mark.parametrize("order", ["check3_first", "check12_first"])
def test_t2_a1_rewritten_check12_digest_in_all_three_copies_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str
) -> None:
    env = _joined_env_in_order(tmp_path, monkeypatch, order)
    original = env.report()
    fake = "sha256:" + "b" * 64

    def change(doc: dict) -> None:
        block = doc["second_source_check"]
        old = block["findings"][0]["digest"]
        block["findings"][0]["digest"] = fake
        a_ids = block["applied"][0]["finding_digests"]
        a_ids[a_ids.index(old)] = fake
        c_ids = doc["corrections"][0]["finding_digests"]
        c_ids[c_ids.index(old)] = fake

    rewrite_report(env, change)
    assert not guard(env).ok
    _restore(env, original)
    assert guard(env).ok


def test_t3_p1_rewritten_old_close_delivered_digest_and_check3_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _joined_env(tmp_path, monkeypatch)
    original = env.report()
    delivered = env.result()["delivered"]
    bar = delivered.bar_on(SYM, DAY)
    assert bar is not None and bar.close is not None
    changed = replace(bar, close=bar.close - D("0.01"))
    bars = tuple(changed if b.day == DAY else b for b in delivered.bars_of(SYM))
    flags = large_move_flags(SYM, bars, delivered.splits.get(SYM, ()), env.p.quality)
    altered = next(i.record_digest for i in flags if i.day == DAY)

    def change(doc: dict) -> None:
        doc["corrections"][0]["old_value"] = str(changed.close)
        doc["second_source_check"]["findings"][0]["record_digest"] = bar_digest(changed)
        doc["corrections"][0]["finding_digests"][1] = altered
        doc["second_source_check"]["applied"][0]["finding_digests"][1] = altered

    rewrite_report(env, change)
    result = guard(env)
    assert not result.ok
    assert any("delivered bar" in e for e in result.errors), result.errors
    _restore(env, original)
    assert guard(env).ok


@pytest.mark.parametrize("case", [
    "changed_digest",
    "missing_detail",
    "duplicate_open",
    "removed",
    "is_flag_check12",
])
def test_t4_visible_check12_rewrites_on_corrected_bar_are_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    env = _small_correction(tmp_path, monkeypatch, "close")
    original = env.report()
    fake = "sha256:" + "f" * 64

    def change(doc: dict) -> None:
        if case == "changed_digest":
            doc["visible_issues"][0]["record_digest"] = fake
        elif case == "missing_detail":
            doc["visible_issues"][0]["detail"] = "missing_kibot_bar close"
        elif case == "duplicate_open":
            doc["visible_issues"].append(dict(doc["visible_issues"][0], detail="price_gap open"))
            doc["visible_count"] += 1
        elif case == "removed":
            doc["visible_issues"] = []
            doc["visible_count"] = 0
        elif case == "is_flag_check12":
            doc["visible_issues"][0]["is_flag"] = False

    rewrite_report(env, change)
    assert not guard(env).ok
    _restore(env, original)
    assert guard(env).ok


def test_t4_visible_check3_is_flag_rewrite_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _last_session_check3_env(tmp_path, monkeypatch)
    original = env.report()
    idx, = [i for i, issue in enumerate(original["visible_issues"]) if issue["check"] == 3]
    rewrite_report(env, lambda doc: doc["visible_issues"][idx].update(is_flag=False))
    assert not guard(env).ok
    _restore(env, original)
    assert guard(env).ok


def test_t5_fixed_close_outcome_must_match_corrections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env1 = _five_supplies_env(tmp_path / "five", monkeypatch)
    orig1 = env1.report()
    rewrite_report(env1, lambda doc: doc["fixed_close"].update(outcome="after_correct_fact"))
    assert not guard(env1).ok
    _restore(env1, orig1)
    assert guard(env1).ok

    env2 = _fixed_close_corrected_env(tmp_path / "fixed", monkeypatch)
    orig2 = env2.report()
    rewrite_report(env2, lambda doc: doc["fixed_close"].update(outcome="as_delivered"))
    assert not guard(env2).ok
    _restore(env2, orig2)
    assert guard(env2).ok


def test_t6_second_source_trailing_zero_on_gap_field_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _confirmed_env(tmp_path, monkeypatch)
    original_rows = deepcopy(_accepted_receipt(env)["data"]["bound_bars"])
    assert "." in original_rows[0]["second_source"]["close"]
    rewrite_bound_bars(env, lambda rows: rows[0]["second_source"].update(
        close=rows[0]["second_source"]["close"] + "0"))
    assert not guard(env).ok
    rewrite_bound_bars(env, lambda rows: (rows.clear(), rows.extend(original_rows)))
    assert guard(env).ok


def test_t6_smallest_valid_price_round_trip_preserves_scale() -> None:
    smallest = D("0.000000000000000001")
    stored = decimal_str(smallest)
    assert stored == "0.000000000000000001"
    parsed = parse_report_price(stored)
    assert parsed == smallest and str(parsed) == str(smallest)
    bar = regular_bar(DAY, D("1"), D("2"), D("1"), D("1"), D("10"), D("1"))
    i1 = second_source_bar_findings(SYM, bar, (smallest, smallest), D("100"))
    i2 = second_source_bar_findings(SYM, bar, (parsed, parsed), D("100"))
    assert [i.record_digest for i in i1] == [i.record_digest for i in i2]


@pytest.mark.parametrize("order", ["check12_first", "check3_first"])
@pytest.mark.parametrize("drop_kind", ["check3", "check12"])
def test_t7_removing_either_joined_digest_from_both_lists_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, order: str, drop_kind: str
) -> None:
    env = _joined_env_in_order(tmp_path, monkeypatch, order)
    original = env.report()

    def change(doc: dict) -> None:
        c12 = doc["second_source_check"]["findings"][0]["digest"]
        c_ids = doc["corrections"][0]["finding_digests"]
        a_ids = doc["second_source_check"]["applied"][0]["finding_digests"]
        target = c12 if drop_kind == "check12" else next(d for d in c_ids if d != c12)
        doc["corrections"][0]["finding_digests"] = [d for d in c_ids if d != target]
        doc["second_source_check"]["applied"][0]["finding_digests"] = [d for d in a_ids if d != target]

    rewrite_report(env, change)
    assert not guard(env).ok
    _restore(env, original)
    assert guard(env).ok


def test_t8_a_full_rewrite_of_p1_with_bound_bars_fails_on_committed_record_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _joined_env(tmp_path, monkeypatch)
    delivered = env.result()["delivered"]
    bar = delivered.bar_on(SYM, DAY)
    assert bar is not None and bar.close is not None
    changed = replace(bar, close=bar.close - D("0.01"))
    bars = tuple(changed if b.day == DAY else b for b in delivered.bars_of(SYM))
    altered3 = next(
        i.record_digest for i in large_move_flags(SYM, bars, delivered.splits.get(SYM, ()), env.p.quality)
        if i.day == DAY
    )
    ss = _accepted_receipt(env)["data"]["bound_bars"][0]["second_source"]
    new_finding, = second_source_bar_findings(
        SYM, changed, (parse_report_price(ss["open"]), parse_report_price(ss["close"])),
        env.p.acceptance["gross_error_limit_bps"],
    )
    rewrite_bound_bars(env, lambda rows: rows[0].update(delivered_bar_digest=bar_digest(changed)))

    def change_report(doc: dict) -> None:
        doc["corrections"][0]["old_value"] = str(changed.close)
        doc["second_source_check"]["findings"][0]["record_digest"] = bar_digest(changed)
        doc["second_source_check"]["findings"][0]["digest"] = new_finding.record_digest
        doc["corrections"][0]["finding_digests"] = [new_finding.record_digest, altered3]
        doc["second_source_check"]["applied"][0]["finding_digests"] = [new_finding.record_digest, altered3]

    rewrite_report(env, change_report)
    result = guard(env)
    assert not result.ok
    assert any("record digest" in e or "committed" in e for e in result.errors), result.errors


def test_t8_b_and_c_removed_or_extra_bound_bar_row_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _confirmed_env(tmp_path, monkeypatch)
    original_rows = deepcopy(_accepted_receipt(env)["data"]["bound_bars"])

    # (b) removed row
    rewrite_bound_bars(env, lambda rows: rows.clear())
    assert not guard(env).ok

    # restore
    rewrite_bound_bars(env, lambda rows: rows.extend(original_rows))
    assert guard(env).ok

    # (c) added row for an in-band bar in sorted order
    other_day = date(2006, 7, 13)
    other_bar = env.bar(SYM, other_day)
    extra = {
        "symbol": SYM,
        "session": other_day.isoformat(),
        "delivered_bar_digest": bar_digest(other_bar),
        "second_source": {"open": decimal_str(other_bar.open), "close": decimal_str(other_bar.close)},
    }
    rewrite_bound_bars(env, lambda rows: rows.append(extra))
    assert not guard(env).ok


def test_t8_d_changed_second_source_close_on_confirmed_finding_fails_on_committed_record_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _confirmed_env(tmp_path, monkeypatch)
    bar = env.bar(SYM, DAY)
    row = _accepted_receipt(env)["data"]["bound_bars"][0]
    old_ss = row["second_source"]
    new_close = parse_report_price(old_ss["close"]) - D("0.50")
    new_close_str = decimal_str(new_close)
    new_finding, = second_source_bar_findings(
        SYM, bar, (parse_report_price(old_ss["open"]), new_close),
        env.p.acceptance["gross_error_limit_bps"],
    )
    rewrite_bound_bars(env, lambda rows: rows[0]["second_source"].update(close=new_close_str))

    def change_report(doc: dict) -> None:
        block = doc["second_source_check"]
        block["findings"][0]["digest"] = new_finding.record_digest
        block["applied"][0]["finding_digests"] = [new_finding.record_digest]
        doc["visible_issues"][0]["record_digest"] = new_finding.record_digest

    rewrite_report(env, change_report)
    result = guard(env)
    assert not result.ok
    assert any("record digest" in e or "committed" in e for e in result.errors), result.errors


@pytest.mark.parametrize("case", [
    "missing_key",
    "missing_row_key",
    "int_price",
    "float_price",
    "exponent_price",
    "nan_price",
    "extra_row_key",
    "extra_ss_key",
    "repeated_row",
    "wrong_order",
    "invalid_day",
    "list_symbol",
    "duplicate_receipt",
])
def test_t9_malformed_bound_bars_returns_guard_error_without_raising_or_leaking_prices(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    env = _two_day_confirmed_env(tmp_path, monkeypatch) if case == "wrong_order" else _confirmed_env(tmp_path, monkeypatch)
    rows_before = _accepted_receipt(env)["data"]["bound_bars"]
    secrets: list[str] = ["98765", "98765.43"]
    for row in rows_before:
        if row["second_source"] is not None:
            secrets.extend([row["second_source"]["open"], row["second_source"]["close"]])
        bar = env.bar(row["symbol"], date.fromisoformat(row["session"]))
        secrets.extend([decimal_str(bar.open), decimal_str(bar.close)])

    if case == "missing_key":
        _rewrite_ledger_records(env, lambda recs: recs[-1]["data"].pop("bound_bars"))
    elif case == "missing_row_key":
        rewrite_bound_bars(env, lambda rows: rows[0].pop("delivered_bar_digest"))
    elif case == "int_price":
        rewrite_bound_bars(env, lambda rows: rows[0]["second_source"].update(close=98765))
    elif case == "float_price":
        ledger = env.research / "ledger" / "run-ledger.jsonl"
        lines = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
        lines[-1]["data"]["bound_bars"][0]["second_source"]["close"] = 98765.43
        ledger.write_text("\n".join(json.dumps(r) for r in lines) + "\n")
    elif case == "exponent_price":
        rewrite_bound_bars(env, lambda rows: rows[0]["second_source"].update(close="1e4"))
    elif case == "nan_price":
        rewrite_bound_bars(env, lambda rows: rows[0]["second_source"].update(close="NaN"))
    elif case == "extra_row_key":
        rewrite_bound_bars(env, lambda rows: rows[0].update(extra="x"))
    elif case == "extra_ss_key":
        rewrite_bound_bars(env, lambda rows: rows[0]["second_source"].update(high="98765.43"))
    elif case == "repeated_row":
        rewrite_bound_bars(env, lambda rows: rows.append(deepcopy(rows[0])))
    elif case == "wrong_order":
        rewrite_bound_bars(env, lambda rows: rows.reverse())
    elif case == "invalid_day":
        rewrite_bound_bars(env, lambda rows: rows[0].update(session="2006-02-29"))
    elif case == "list_symbol":
        rewrite_bound_bars(env, lambda rows: rows[0].update(symbol=["SPY"]))
    elif case == "duplicate_receipt":
        def dup(recs: list[dict]) -> None:
            copy = deepcopy(recs[-1])
            copy["seq"] = recs[-1]["seq"] + 1
            recs.append(copy)
        _rewrite_ledger_records(env, dup)

    result = guard(env)
    assert not result.ok
    joined = "\n".join(result.errors)
    for secret in secrets:
        assert secret not in joined, (secret, joined)


def _run_backtest(env, monkeypatch: pytest.MonkeyPatch, state_dir: Path) -> tuple[int, str, str]:
    monkeypatch.setenv("TRADA_CODE_COMMIT", "0000000")
    state_dir.mkdir(exist_ok=True)
    return capture(
        cli.main,
        [
            "--config", str(env.repo / "config" / "trada.toml"),
            "--state-dir", str(state_dir),
            "backtest",
            "--prereg", str(env.prereg_dir / "base-trend-002.toml"),
            "--window", "train-1",
            "--variant", "1",
        ],
    )


def _ledger_records(env) -> list[dict]:
    ledger = env.research / "ledger" / "run-ledger.jsonl"
    return [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]


@pytest.mark.parametrize("case", [
    "text_number",
    "missing_number",
    "duplicate_number",
    "bool_number",
])
def test_malformed_vintage_accepted_receipt_refuses_before_run_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    env = passing_env(tmp_path, monkeypatch)
    accept(env)

    def mutate(recs: list[dict]) -> None:
        last_va = [r for r in recs if r["type"] == "vintage_accepted"][-1]
        if case == "bool_number":
            last_va["data"]["number"] = True
            return
        extra = deepcopy(last_va)
        extra["seq"] = recs[-1]["seq"] + 1
        if case == "text_number":
            extra["data"]["number"] = "2"
        elif case == "missing_number":
            extra["data"].pop("number")
        elif case == "duplicate_number":
            pass
        recs.append(extra)

    _rewrite_ledger_records(env, mutate)
    rc, out, err = _run_backtest(env, monkeypatch, tmp_path / "state")
    assert rc == 64, out + err
    recs = _ledger_records(env)
    assert not any(r["type"] == "run_started" for r in recs)
    assert not any(r["type"] == "run_completed" for r in recs)
    failed = [r for r in recs if r["type"] == "run_failed"]
    assert failed and failed[-1]["data"].get("refused") is True
    error_text = failed[-1]["data"]["error"]
    assert "vintage_accepted" in error_text
    assert "True" not in error_text


def test_two_vintage_ledger_with_malformed_newer_receipt_refuses_before_run_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = passing_env(tmp_path, monkeypatch)
    accept(env)

    def shifted_open(bar: Bar) -> Bar:
        assert bar.open is not None and bar.high is not None and bar.low is not None
        new_open = (bar.open + D("0.50")).quantize(D("0.01"))
        return replace(bar, open=new_open, high=max(bar.high, new_open), low=min(bar.low, new_open))

    env.src.changes = {(SYM, DAY): shifted_open}
    second = write_kibot(env.research, env.src, env.p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    rc_bars, out_bars, err_bars = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc_bars == 0, out_bars + err_bars
    rc_snap, out_snap, err_snap = env.snapshot()
    assert rc_snap == 0, out_snap + err_snap
    assert not guard(env).ok

    def corrupt_newer(recs: list[dict]) -> None:
        va = [r for r in recs if r["type"] == "vintage_accepted"]
        assert len(va) == 2 and va[-1]["data"]["number"] == 2
        va[-1]["data"]["number"] = "2"

    _rewrite_ledger_records(env, corrupt_newer)
    rc, out, err = _run_backtest(env, monkeypatch, tmp_path / "state")
    assert rc == 64, out + err
    recs = _ledger_records(env)
    assert not any(r["type"] == "run_started" for r in recs)
    assert not any(r["type"] == "run_completed" for r in recs)
    failed = [r for r in recs if r["type"] == "run_failed"]
    assert failed and failed[-1]["data"].get("refused") is True
    assert "malformed vintage_accepted" in failed[-1]["data"]["error"]


@pytest.mark.parametrize("bad_identity", [None, []])
def test_malformed_run_started_identity_refuses_before_run_starts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_identity: object
) -> None:
    env = passing_env(tmp_path, monkeypatch)
    accept(env)

    def add_bad_start(recs: list[dict]) -> None:
        last = recs[-1]
        recs.append({
            "v": last["v"],
            "seq": last["seq"] + 1,
            "ts": last["ts"],
            "type": "run_started",
            "data": {"identity": bad_identity, "variant": 1, "window": "train-1", "pair": [1, 0]},
            "prev_hash": "",
            "hash": "",
        })

    _rewrite_ledger_records(env, add_bad_start)
    starts_before = sum(1 for r in _ledger_records(env) if r["type"] == "run_started")
    rc, out, err = _run_backtest(env, monkeypatch, tmp_path / "state")
    assert rc == 64, out + err
    recs = _ledger_records(env)
    assert sum(1 for r in recs if r["type"] == "run_started") == starts_before
    assert not any(r["type"] == "run_completed" for r in recs)
    failed = [r for r in recs if r["type"] == "run_failed"]
    assert failed and failed[-1]["data"].get("refused") is True
    assert "malformed run_started" in failed[-1]["data"]["error"]


def test_t10_guard_reads_ledger_exactly_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _joined_env(tmp_path, monkeypatch)
    calls = 0
    real_records = Ledger.records

    def counted_records(self):
        nonlocal calls
        calls += 1
        return real_records(self)

    monkeypatch.setattr(Ledger, "records", counted_records)
    result = guard(env)
    assert result.ok, result.errors
    assert calls == 1


@pytest.mark.parametrize("bad_price", ["1E+1000000", "1E+2"])
def test_t11_extreme_second_source_price_refused_with_exit_64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_price: str
) -> None:
    env = passing_env(tmp_path, monkeypatch)
    bar = env.bar(SYM, DAY)
    finding = second_source_finding(SYM, bar, "close", REASON_PRICE_GAP, str(D(bad_price)))
    confirm(env, finding)
    commit(env.repo, "valid confirmation")

    spec = json.loads((env.research / "field-evidence.json").read_text())["second_source"]
    entry = spec["files"][SYM]
    acc = env.research / "acceptance"
    csv_path = acc / entry["copy"]
    rec_path = acc / entry["receipt"]
    raw_lines = csv_path.read_text("ascii").splitlines()
    target = f"{DAY.month:02d}/{DAY.day:02d}/{DAY.year},"
    replaced = []
    for line in raw_lines:
        if line.startswith(target):
            cells = line.split(",")
            cells[4] = bad_price
            line = ",".join(cells)
        replaced.append(line)
    new_raw = ("\r\n".join(replaced) + "\r\n").encode("ascii")
    csv_path.write_bytes(new_raw)
    meta = json.loads(rec_path.read_text("utf-8"))
    meta["sha256"] = entry["sha256"] = sha(new_raw)
    rec_bytes = json.dumps(meta).encode("utf-8")
    rec_path.write_bytes(rec_bytes)
    entry["receipt_sha256"] = sha(rec_bytes)
    write_evidence(env.research, env.p, spec)

    for run in (env.check, env.snapshot):
        rc, out, err = run()
        combined = out + err
        assert rc == 64, combined
        assert "plain decimal form" in combined, combined
        assert "Overflow" not in combined
        assert bad_price not in combined
    assert not (env.research / "snapshots" / "vintage-1").exists()
    recs = Ledger(env.research, __import__("trada.clock", fromlist=["SystemClock"]).SystemClock()).records()
    assert not any(r["type"] == "vintage_accepted" for r in recs)


def test_t11_extreme_vendor_close_in_cache_csv_exits_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    limit = csv.field_size_limit()
    extreme = D("1E+1000000")

    def huge(bar: Bar) -> Bar:
        return replace(bar, close=extreme, high=extreme, vendor_adj_close=extreme)

    env = passing_env(tmp_path, monkeypatch, fetch=False)
    second = write_kibot(env.research, env.src, env.p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    env.src.changes = {(SYM, DAY): huge}
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, out + err

    config_path = env.repo / "config" / "trada.toml"
    for fetch_command in ("check", "snapshot"):
        rc, out, err = capture(
            cli.main,
            ["--config", str(config_path), "fetch", fetch_command, "--registration", env.p.id],
        )
        combined = out + err
        assert rc == 1, combined
        assert out == ""
        assert err.strip() == f"internal error: Error: field larger than field limit ({limit})"
        assert "Overflow" not in combined
        assert "1E+1000000" not in combined
        assert "0" * 50 not in combined
        _assert_no_vintage_written(env.research)
    assert csv.field_size_limit() == limit


@pytest.mark.parametrize("field", ["close", "open"])
def test_t11_extreme_vendor_price_after_read_refused_with_exit_64(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, field: str
) -> None:
    env = passing_env(tmp_path, monkeypatch)
    real_bars = PinnedReader.bars
    extreme = D("1E+1000000")

    def injected_bars(self, symbol: str):
        bars = real_bars(self, symbol)
        if symbol != SYM:
            return bars
        return tuple(
            replace(b, **{field: extreme}) if b.day == DAY else b
            for b in bars
        )

    monkeypatch.setattr(PinnedReader, "bars", injected_bars)
    for run in (env.check, env.snapshot):
        rc, out, err = run()
        combined = out + err
        assert rc == 64, combined
        assert "Overflow" not in combined
        assert "1E+1000000" not in combined
        assert "0" * 50 not in combined
    assert not (env.research / "snapshots" / "vintage-1").exists()
    ledger_lines = [
        json.loads(line)
        for line in (env.research / "ledger" / "run-ledger.jsonl").read_text().splitlines()
        if line.strip()
    ]
    assert not any(r["type"] == "vintage_accepted" for r in ledger_lines)


@pytest.mark.parametrize("schema_version", ["schema7", "schema8"])
@pytest.mark.parametrize("fetch_command", ["check", "snapshot"])
def test_cache_digest_mismatch_preserves_exit_code_and_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    schema_version: str,
    fetch_command: str,
) -> None:
    if schema_version == "schema7":
        from tests.support.fetch_env import _passing_fetch_env

        repo, research, src, prereg = _passing_fetch_env(tmp_path, monkeypatch)
        rc_bars, out_bars, err_bars = capture(
            trada_fetch.main, "bars", source_obj=src, registration=prereg.id
        )
        assert rc_bars == 0, out_bars + err_bars
        cache_dir = Path(os.environ["TRADA_CACHE_DIR"])
        source_name = prereg.data_source
        registration_id = prereg.id
    else:
        env = passing_env(tmp_path, monkeypatch)
        repo = env.repo
        research = env.research
        cache_dir = env.cache
        source_name = env.src.name
        registration_id = env.p.id

    config_path = repo / "config" / "trada.toml"
    rc_ok, out_ok, err_ok = capture(
        cli.main,
        ["--config", str(config_path), "fetch", "check", "--registration", registration_id],
    )
    assert rc_ok == 0, out_ok + err_ok

    gen_id = (cache_dir / "v1" / source_name / "CURRENT").read_text(encoding="utf-8").strip()
    bar_file = cache_dir / "v1" / source_name / "generations" / gen_id / "bars" / "SPY.csv"
    bar_file.chmod(0o644)
    bar_file.write_bytes(bar_file.read_bytes() + b"\n")

    rc, out, err = capture(
        cli.main,
        ["--config", str(config_path), "fetch", fetch_command, "--registration", registration_id],
    )
    assert rc == 1, out + err
    assert out == ""
    assert err.strip() == "internal error: CacheError: SPY bars: file digest does not match"
    assert not (research / "snapshots" / "vintage-1").exists()
    ledger_lines = [
        json.loads(line)
        for line in (research / "ledger" / "run-ledger.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert not any(r["type"] == "vintage_accepted" for r in ledger_lines)


def _env_with_bar_mutation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    schema_version: str,
    mutate_bar: Callable[[Bar], Bar],
) -> tuple[Path, Path, str]:
    if schema_version == "schema7":
        from tests.support.fetch_env import _passing_fetch_env

        repo, research, src, prereg = _passing_fetch_env(tmp_path, monkeypatch)
        orig_fetch_bars = src.fetch_bars

        def wrapped_fetch_bars(symbol: str, start: date, end: date) -> tuple[Bar, ...]:
            bars = orig_fetch_bars(symbol, start, end)
            if symbol != SYM:
                return bars
            return tuple(mutate_bar(b) if b.day == DAY else b for b in bars)

        src.fetch_bars = wrapped_fetch_bars
        rc_bars, out_bars, err_bars = capture(
            trada_fetch.main, "bars", source_obj=src, registration=prereg.id
        )
        assert rc_bars == 0, out_bars + err_bars
        return repo, research, prereg.id

    env = passing_env(tmp_path, monkeypatch, fetch=False)
    second = write_kibot(env.research, env.src, env.p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(write_evidence(env.research, env.p, second)))
    env.src.changes = {(SYM, DAY): mutate_bar}
    rc_bars, out_bars, err_bars = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc_bars == 0, out_bars + err_bars
    return env.repo, env.research, env.p.id


def _assert_no_vintage_written(research: Path) -> None:
    assert not (research / "snapshots" / "vintage-1").exists()
    ledger_lines = [
        json.loads(line)
        for line in (research / "ledger" / "run-ledger.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert not any(r["type"] == "vintage_accepted" for r in ledger_lines)


@pytest.mark.parametrize("schema_version", ["schema7", "schema8"])
@pytest.mark.parametrize(
    "field", ["volume", "open", "high", "low", "close", "vendor_adj_close"]
)
def test_oversized_csv_field_preserves_exit_1_and_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    schema_version: str,
    field: str,
) -> None:
    limit = csv.field_size_limit()
    oversized = D(f"1E+{limit}")
    repo, research, registration_id = _env_with_bar_mutation(
        tmp_path,
        monkeypatch,
        schema_version,
        lambda bar: replace(bar, **{field: oversized}),
    )
    config_path = repo / "config" / "trada.toml"
    for fetch_command in ("check", "snapshot"):
        rc, out, err = capture(
            cli.main,
            ["--config", str(config_path), "fetch", fetch_command, "--registration", registration_id],
        )
        combined = out + err
        assert rc == 1, combined
        assert out == ""
        assert err.strip() == f"internal error: Error: field larger than field limit ({limit})"
        assert "Overflow" not in combined
        assert f"1E+{limit}" not in combined
        assert "0" * 50 not in combined
        _assert_no_vintage_written(research)
    assert csv.field_size_limit() == limit


def test_non_limit_csv_error_preserves_exit_1_in_schema8(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    env = passing_env(tmp_path, monkeypatch)

    def raise_csv_error(self: PinnedReader, *args: object, **kwargs: object) -> None:
        raise csv.Error("unexpected end of data")

    monkeypatch.setattr(PinnedReader, "__init__", raise_csv_error)
    config_path = env.repo / "config" / "trada.toml"
    for fetch_command in ("check", "snapshot"):
        rc, out, err = capture(
            cli.main,
            ["--config", str(config_path), "fetch", fetch_command, "--registration", env.p.id],
        )
        assert rc == 1, out + err
        assert out == ""
        assert err.strip() == "internal error: Error: unexpected end of data"
        _assert_no_vintage_written(env.research)


def test_t12_schema7_ledger_passes_without_bound_bars(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests import test_research_cli as legacy

    repo, research, p = legacy._complete_scenario(tmp_path / "legacy")
    legacy._provenance(monkeypatch, repo)
    recs = [
        json.loads(line)
        for line in (research / "ledger" / "run-ledger.jsonl").read_text().splitlines()
        if line.strip()
    ]
    receipt = [r for r in recs if r["type"] == "vintage_accepted"][-1]
    assert "bound_bars" not in receipt["data"]
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(
        p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
        p.sizing.share_mode, p.sizing.quantity_step,
    )
    result = authorize_real_run(
        prereg_dir=repo / "prereg", registration_id=p.id, limits=limits,
        sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
        calendar=legacy.CAL, research_dir=research, package_dir=PKG,
        window="train-1", pair=(1, 0),
    )
    assert result.ok, result.errors


def test_t13_check_second_source_matches_pre_refactor_baseline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env0 = passing_env(tmp_path / "base", monkeypatch, fetch=False)
    bar = env0.src.fetch_bars(SYM, DAY, DAY)[0]
    day2 = date(2006, 7, 13)
    bar2 = env0.src.fetch_bars(SYM, day2, day2)[0]
    day3 = date(2006, 7, 14)
    kibot_changes = {
        SYM: {
            DAY: ((bar.open * D("0.95")).quantize(D("0.01")), bar.close),
            day2: (bar2.open, (bar2.close * D("1.05")).quantize(D("0.01"))),
        }
    }
    env = passing_env(tmp_path / "run", monkeypatch, kibot_changes=kibot_changes, kibot_drop={SYM: (day3,)})
    res = env.result()
    issues, counts = check_second_source(res["delivered"], res["second_source"].rows, D("100"), cutoff=res["cutoff"])
    actual = [
        (i.record_digest, i.symbol, i.day.isoformat(), i.detail, i.is_flag, dict(i.inputs or {}))
        for i in issues
    ]
    expected = [
        (
            "sha256:b212b4a0b45e208716a582ffd1236b21cf78954f71c15af9ddef8288eac07246",
            "SPY", "2006-07-12", "price_gap open", True,
            {
                "field": "open", "reason": "price_gap", "bar_class": "regular",
                "bar_digest": "sha256:ad25e7f2ca6788c6f3d9cda3b8fabf79904cffe73f3386d016863cd50b5fde0e",
                "second_source": "103.90",
            },
        ),
        (
            "sha256:a21a13bd265423b84206df0eb18d8fc49ddee09725e5797d9ed17a3f97c28fe5",
            "SPY", "2006-07-13", "price_gap close", True,
            {
                "field": "close", "reason": "price_gap", "bar_class": "regular",
                "bar_digest": "sha256:4d10b0dcad849166c252058b45443cedefdedeca2564f6aa425ac730de1dbc98",
                "second_source": "114.66",
            },
        ),
        (
            "sha256:fe6ece97690b2d21ef90e7d873b8e4d45063d44cc4fd696b34a7f8527aef09e7",
            "SPY", "2006-07-14", "missing_kibot_bar open", True,
            {
                "field": "open", "reason": "missing_kibot_bar", "bar_class": "regular",
                "bar_digest": "sha256:1dde104dc1513b1eafe8221d6173408c779ca754bb132e3eddc7d9104d8be48a",
                "second_source": "missing_kibot_bar",
            },
        ),
        (
            "sha256:382078b36a34222bf1270e4914dea645e50ebaeb5ca31b4b5b7044df42366df9",
            "SPY", "2006-07-14", "missing_kibot_bar close", True,
            {
                "field": "close", "reason": "missing_kibot_bar", "bar_class": "regular",
                "bar_digest": "sha256:1dde104dc1513b1eafe8221d6173408c779ca754bb132e3eddc7d9104d8be48a",
                "second_source": "missing_kibot_bar",
            },
        ),
    ]
    assert actual == expected
    assert counts["SPY"]["2006"] == {
        "regular": 251, "no_trade": 0, "no_eligible_price": 0,
        "in_band": 498, "price_gap": 2, "missing_kibot_bar": 2,
        "vendor_bar_without_price": 0,
    }
    assert hash_canonical(counts) == "sha256:ba40c404aa15195a29ef70850ecc20f56c00251c14e83dbc6ddd2f2015fa99b5"


def test_t14_no_bound_or_delivered_prices_in_outputs_logs_or_run_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    env, bar = _move_env(tmp_path / "joined", monkeypatch, close_gap=True)
    gap, = env.findings(reason="price_gap", symbol=SYM, field="close")
    true_close = (bar.close / D("1.30")).quantize(D("0.01"))
    correct(env, gap.record_digest, SYM, DAY, "close", str(true_close))
    commit(env.repo, "entry")

    delivered_prices = {decimal_str(bar.open), decimal_str(bar.close), str(bar.open), str(bar.close)}
    ss_pair = env.result()["second_source"].rows[SYM][DAY]
    ss_prices = {decimal_str(ss_pair[0]), decimal_str(ss_pair[1]), str(ss_pair[0]), str(ss_pair[1])}
    forbidden = delivered_prices | ss_prices

    rc_chk, out_chk, err_chk = env.check()
    assert rc_chk == 0, out_chk + err_chk
    rc_snap, out_snap, err_snap = env.snapshot()
    assert rc_snap == 0, out_snap + err_snap
    from tests.support.bt002 import authorize
    authorize(env.repo, out_snap)

    for text in (out_chk, err_chk, out_snap, err_snap, caplog.text):
        for price in forbidden:
            assert price not in text, (price, text)

    # Refused backtest CLI on tampered bound_bars and on malformed bound_bars.
    monkeypatch.setenv("TRADA_CODE_COMMIT", "0000000")
    config_path = env.repo / "config" / "trada.toml"
    prereg_path = env.prereg_dir / "base-trend-002.toml"
    state_dir = tmp_path / "state"
    state_dir.mkdir()

    for bad_close in (decimal_str(ss_pair[1]) + "0", "987654.321bad"):
        caplog.clear()
        rewrite_bound_bars(env, lambda rows, v=bad_close: rows[0]["second_source"].update(close=v))
        rc_bt, out_bt, err_bt = capture(
            cli.main,
            [
                "--config", str(config_path),
                "--state-dir", str(state_dir),
                "backtest",
                "--prereg", str(prereg_path),
                "--window", "train-1",
                "--variant", "1",
            ],
        )
        assert rc_bt == 64, out_bt + err_bt
        recs = [
            json.loads(line)
            for line in (env.research / "ledger" / "run-ledger.jsonl").read_text().splitlines()
            if line.strip()
        ]
        failed = [r for r in recs if r["type"] == "run_failed"][-1]
        run_failed_error = failed["data"]["error"]
        for text in (out_bt, err_bt, caplog.text, run_failed_error):
            for price in forbidden | {bad_close, "987654.321"}:
                assert price not in text, (price, text)

    # Malformed cell in second-source file must not echo its input.
    caplog.clear()
    env_bad = passing_env(tmp_path / "malformed_ss", monkeypatch)
    spec = json.loads((env_bad.research / "field-evidence.json").read_text())["second_source"]
    entry = spec["files"][SYM]
    acc = env_bad.research / "acceptance"
    csv_path = acc / entry["copy"]
    rec_path = acc / entry["receipt"]
    sentinel = "$987.65"
    lines = csv_path.read_text("ascii").splitlines()
    cells = lines[0].split(",")
    cells[4] = sentinel
    lines[0] = ",".join(cells)
    new_raw = ("\r\n".join(lines) + "\r\n").encode("ascii")
    csv_path.write_bytes(new_raw)
    meta = json.loads(rec_path.read_text("utf-8"))
    meta["sha256"] = entry["sha256"] = sha(new_raw)
    rec_bytes = json.dumps(meta).encode("utf-8")
    rec_path.write_bytes(rec_bytes)
    entry["receipt_sha256"] = sha(rec_bytes)
    write_evidence(env_bad.research, env_bad.p, spec)

    for run in (env_bad.check, env_bad.snapshot):
        rc_m, out_m, err_m = run()
        assert rc_m == 64
        for text in (out_m, err_m, caplog.text):
            assert sentinel not in text and "987.65" not in text, text


def test_a_guarded_schema_8_run_records_the_source_and_the_plan(tmp_path, monkeypatch, capsys):
    from tests.support.bt002 import passing_env
    from tests.support.fetch_env import _guarded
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


_BAD_BAR_PRICES = (
    ("open", ("1E+2", "1e300000000", "+100")),
    ("high", ("01.5", "1.", "1E+1000000")),
    ("low", ("NaN", "-1", "0")),
    ("close", ("0.00", "1.1234567890123456789")),
    ("vendor_adj_close", (" 100", "100 ")),
)


def _rewrite_bar_price(
    folder: Path,
    field: str,
    text: str | None,
    *,
    sealed: bool = False,
    cutoff: str | None = None,
) -> tuple[str, str]:
    from trada.data.cache import BAR_COLUMNS, _csv_bytes, _file_entry, generation_digest

    manifest = folder / "manifest.json"
    doc = json.loads(manifest.read_bytes())
    entry = next(
        e for e in doc["files"] if e["symbol"] == "SPY" and e["kind"] == "bars"
    )
    path = folder / "bars" / "SPY.csv"
    rows = list(csv.DictReader(io.StringIO(path.read_text())))
    if sealed:
        rows.append(dict(rows[-1], date="2011-02-02"))
    if cutoff is not None:
        doc["cutoff_session"] = cutoff
    if text is not None:
        rows[-1][field] = text
    raw = _csv_bytes(BAR_COLUMNS, rows)
    path.chmod(0o644)
    path.write_bytes(raw)
    entry.update(_file_entry("SPY", "bars", rows, raw, BAR_COLUMNS))
    doc["generation_digest"] = generation_digest(doc)
    manifest.chmod(0o644)
    manifest.write_text(canonical_dumps(doc))
    return rows[-1]["date"], doc["generation_digest"]


@pytest.mark.parametrize("schema", ["schema7", "schema8"])
@pytest.mark.parametrize("field,prices", _BAD_BAR_PRICES)
def test_cache_bar_price_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    field: str,
    prices: tuple[str, ...],
) -> None:
    repo, research, registration = _env_with_bar_mutation(
        tmp_path, monkeypatch, schema, lambda b: b
    )
    (current,) = (Path(os.environ["TRADA_CACHE_DIR"]) / "v1").glob("*/CURRENT")
    folder = current.parent / "generations" / current.read_text().strip()
    caplog.set_level(logging.DEBUG)
    for price in prices:
        day, _ = _rewrite_bar_price(folder, field, price)
        for command in ("check", "snapshot"):
            rc = cli.main(
                [
                    "--config",
                    str(repo / "config" / "trada.toml"),
                    "fetch",
                    command,
                    "--registration",
                    registration,
                ]
            )
            out, err = capsys.readouterr()
            assert rc == 64
            assert out == f"refused: invalid delivered price for SPY {day} {field}\n"
            assert err == caplog.text == ""
            _assert_no_vintage_written(research)


def test_sealed_bar_price_is_unread(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = passing_env(tmp_path, monkeypatch)
    reader = PinnedReader(env.cache, env.src.name)
    _rewrite_bar_price(reader.gen, "open", "1e300000000", sealed=True)
    assert (
        cli.main(
            [
                "--config",
                str(env.repo / "config" / "trada.toml"),
                "fetch",
                "check",
                "--registration",
                "base-trend-002",
            ]
        )
        == 0
    )
    accept(env)
    assert guard(env).ok


@pytest.mark.parametrize("field,prices", _BAD_BAR_PRICES)
def test_snapshot_bar_price_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    field: str,
    prices: tuple[str, ...],
) -> None:
    from tests.support.bt002 import CAL
    from trada.prereg import load_vintages
    from trada.research.guard import GuardError, _verify_snapshot

    env = passing_env(tmp_path, monkeypatch)
    accept(env)
    folder = env.research / "snapshots" / "vintage-1"
    vf = env.prereg_dir / "base-trend-002.vintages.toml"
    caplog.set_level(logging.DEBUG)
    for price in prices:
        day, generation = _rewrite_bar_price(folder, field, price)
        digest = hash_canonical(
            {"generation_digest": generation, "calendar_sha256": CAL.sha256}
        )
        old = _accepted_receipt(env)["data"]["snapshot_digest"]
        vf.write_text(vf.read_text().replace(old, digest))
        rewrite_report(env, lambda doc, value=digest: doc.update(snapshot_digest=value))
        _rewrite_ledger_records(
            env,
            lambda records, value=digest: next(
                r["data"] for r in records if r["type"] == "vintage_accepted"
            ).update(snapshot_digest=value),
        )

        message = f"invalid delivered price for SPY {day} {field}"
        with pytest.raises(GuardError) as exc:
            _verify_snapshot(folder, load_vintages(vf).newest, CAL)
        assert str(exc.value) == message
        result = guard(env)
        reason = f"vintage check failed: {message}"
        assert not result.ok and list(result.errors) == [reason]
        rc, out, err = _run_backtest(env, monkeypatch, tmp_path / "state")
        assert rc == 64
        assert out == caplog.text == ""
        assert err == f"guard: {reason}\nrefused: {reason}\n"
        failed = _ledger_records(env)[-1]
        assert failed["type"] == "run_failed"
        assert failed["data"]["error"] == reason


@pytest.mark.parametrize("schema", ["schema7", "schema8"])
@pytest.mark.parametrize("cutoff", ["20110201", "2011-W05-2"])
def test_noncanonical_cutoff_refuses_before_market_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    cutoff: str,
) -> None:
    repo, research, registration = _env_with_bar_mutation(
        tmp_path, monkeypatch, schema, lambda b: b
    )
    (current,) = (Path(os.environ["TRADA_CACHE_DIR"]) / "v1").glob("*/CURRENT")
    folder = current.parent / "generations" / current.read_text().strip()
    expected = f"refused: generation {folder.name} is a legacy mixed generation; fetch a new generation\n"
    for high in (None, "0100.00"):
        _rewrite_bar_price(folder, "high", high, sealed=high is None, cutoff=cutoff)
        for command in ("check", "snapshot"):
            rc = cli.main(
                [
                    "--config",
                    str(repo / "config" / "trada.toml"),
                    "fetch",
                    command,
                    "--registration",
                    registration,
                ]
            )
            assert rc == 64
            assert capsys.readouterr() == (expected, "")
            _assert_no_vintage_written(research)


@pytest.mark.parametrize("schema", ["schema7", "schema8"])
@pytest.mark.parametrize("bad_price", [False, True])
def test_later_date_errors_preserve_fetch_result(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    bad_price: bool,
) -> None:
    from shutil import copytree

    from tests.test_data_layer import _append_cache_rows

    repo, research, registration = _env_with_bar_mutation(
        tmp_path, monkeypatch, schema, lambda b: b
    )
    (current,) = (Path(os.environ["TRADA_CACHE_DIR"]) / "v1").glob("*/CURRENT")
    folder = current.parent / "generations" / current.read_text().strip()
    if bad_price:
        day, _ = _rewrite_bar_price(folder, "open", "0100.00")

    def run(root: Path) -> tuple[list[tuple[str, str]], dict[Path, bytes]]:
        monkeypatch.setenv("TRADA_RESEARCH_DIR", str(root))
        outputs = []
        for command in ("check", "snapshot"):
            rc = cli.main(
                [
                    "--config",
                    str(repo / "config" / "trada.toml"),
                    "fetch",
                    command,
                    "--registration",
                    registration,
                ]
            )
            out, err = capsys.readouterr()
            assert err == ""
            if bad_price:
                assert rc == 64
                assert out == f"refused: invalid delivered price for SPY {day} open\n"
                _assert_no_vintage_written(root)
            else:
                assert rc == 0, out
            outputs.append((out, err))
        snap = root / "snapshots" / "vintage-1"
        files = {
            p.relative_to(snap): p.read_bytes() for p in snap.rglob("*") if p.is_file()
        }
        assert bool(files) == (not bad_price)
        return outputs, files

    expected = run(copytree(research, tmp_path / "control"))
    dates = ("2011-02-02 ", "2011-02-02T00:00:00Z", "2011-02-30", "not-a-date")
    _append_cache_rows(
        folder,
        "bars",
        [{"date": raw, "bar_class": "regular", "high": "0100.00"} for raw in dates],
    )
    _append_cache_rows(
        folder,
        "events",
        [
            {
                "kind": "dividend",
                "ex_date": raw,
                "amount": "1",
                "announced_on": "2011-01-25" if raw != "not-a-date" else "",
            }
            for raw in dates
        ],
    )
    actual = run(research)
    assert actual == expected
    for out, err in actual[0]:
        for value in ("2011-02-02", "2011-02-30", "not-a-date", "0100.00"):
            assert value not in out + err


@pytest.mark.parametrize("schema", ["schema7", "schema8"])
@pytest.mark.parametrize(
    "kind,row",
    [
        ("bars", {"date": "2006-03-15 "}),
        ("bars", {"date": "2011-02-01T00:00:00Z"}),
        ("events", {"ex_date": "2006-03-15 "}),
        ("events", {"ex_date": "", "pay_date": "2006-03-30"}),
        ("events", {"ex_date": "not-a-date", "pay_date": "2006-03-30"}),
    ],
)
def test_fetch_refuses_bad_training_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    kind: str,
    row: dict[str, str],
) -> None:
    from tests.test_data_layer import _append_cache_rows

    repo, research, registration = _env_with_bar_mutation(
        tmp_path, monkeypatch, schema, lambda b: b
    )
    (current,) = (Path(os.environ["TRADA_CACHE_DIR"]) / "v1").glob("*/CURRENT")
    folder = current.parent / "generations" / current.read_text().strip()
    _append_cache_rows(folder, kind, [row])
    for command in ("check", "snapshot"):
        rc = cli.main(
            [
                "--config",
                str(repo / "config" / "trada.toml"),
                "fetch",
                command,
                "--registration",
                registration,
            ]
        )
        assert rc == 64
        assert capsys.readouterr() == (
            f"refused: invalid training {kind[:-1]} date for SPY\n",
            "",
        )
        _assert_no_vintage_written(research)
