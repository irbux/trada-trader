"""Regression tests for snapshot recovery protection (trada-0016)."""

from __future__ import annotations

import hashlib
import json
import tomllib
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import trada.cli as cli
import trada_fetch
from tests.support.bt002 import (
    BT2,
    NOW,
    Env,
    accept,
    capture,
    passing_env,
    write_evidence,
    write_kibot,
)
from trada.canonical import canonical_dumps
from trada.clock import FixedClock
from trada.data.bars import Bar
from trada.journal import GENESIS_HASH, record_hash
from trada.research.ledger import Ledger


def _folder_hash(folder: Path) -> str | None:
    if not folder.is_dir():
        return None
    entries: list[tuple[str, str | None]] = []
    for path in sorted(folder.rglob("*")):
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        entries.append((path.relative_to(folder).as_posix(), digest))
    return hashlib.sha256(canonical_dumps(entries).encode("utf-8")).hexdigest()


def _prepare_new_bars(env: Env, monkeypatch: pytest.MonkeyPatch, open_shift: str) -> None:
    shift = Decimal(open_shift)

    def shift_open(bar: Bar) -> Bar:
        assert bar.open is not None and bar.high is not None and bar.low is not None
        new_open = bar.open + shift
        return replace(
            bar,
            open=new_open,
            high=max(bar.high, new_open),
            low=min(bar.low, new_open),
        )

    env.src.changes = {("SPY", date(2009, 1, 5)): shift_open}
    second = write_kibot(env.research, env.src, env.p)
    evidence = write_evidence(env.research, env.p, second)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(evidence))
    rc, out, err = capture(trada_fetch.main, "bars", source_obj=env.src)
    assert rc == 0, (rc, out, err)


def _two_committed_vintages(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Env:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    accept(env)
    _prepare_new_bars(env, monkeypatch, "0.50")
    accept(env)
    _prepare_new_bars(env, monkeypatch, "1.00")

    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    committed = tomllib.loads(vintages_path.read_text(encoding="utf-8"))["entry"]
    assert [entry["number"] for entry in committed] == [1, 2]

    ledger = Ledger(env.research, FixedClock(NOW))
    assert ledger.verify() == (True, "")
    numbers = [r["data"]["number"] for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert numbers == [1, 2]
    return env


def _rewrite_ledger(
    env: Env, mutate: Callable[[list[dict[str, object]]], None]
) -> None:
    ledger = Ledger(env.research, FixedClock(NOW))
    records: list[dict[str, object]] = ledger.records()
    mutate(records)
    prev_hash = GENESIS_HASH
    for seq, record in enumerate(records, start=1):
        record["seq"] = seq
        record["prev_hash"] = prev_hash
        record["hash"] = record_hash(record)
        prev_hash = str(record["hash"])
    payload = "".join(canonical_dumps(record) + "\n" for record in records)
    ledger.path.write_text(payload, encoding="utf-8")
    assert ledger.verify() == (True, "")


def _run_fetch_snapshot_cli(env: Env) -> tuple[int, str, str]:
    return capture(
        cli.main,
        [
            "--config",
            str(env.repo / "config" / "trada.toml"),
            "fetch",
            "snapshot",
            "--registration",
            BT2,
        ],
    )


def _va_record(seq: int, number: object, *, include_number: bool = True) -> dict[str, object]:
    data: dict[str, object] = {"scope": "train-1"}
    if include_number:
        data["number"] = number
    return {"seq": seq, "type": "vintage_accepted", "data": data}


def test_recovery_decision_refuses_bad_ledger_and_committed_conflicts(tmp_path: Path) -> None:
    from trada_fetch import RefuseSnapshot, decide_snapshot_recovery

    snapshots_dir = tmp_path / "snapshots"
    snapshots_dir.mkdir()
    (snapshots_dir / "vintage-1").mkdir()
    (snapshots_dir / "vintage-2").mkdir()

    cases: list[tuple[str, list[object], tuple[int, ...], tuple[str, ...]]] = [
        (
            "duplicate_number",
            [_va_record(2, 1), _va_record(3, 1)],
            (1, 2),
            ("1", "2"),
        ),
        (
            "text_number",
            [_va_record(2, 1), _va_record(3, "BAD-SENTINEL")],
            (1, 2),
            ("BAD-SENTINEL",),
        ),
        (
            "bool_true_number",
            [_va_record(2, 1), _va_record(3, True)],
            (1, 2),
            ("True",),
        ),
        (
            "bool_false_number",
            [_va_record(2, 1), _va_record(3, False)],
            (1, 2),
            ("False",),
        ),
        (
            "missing_number",
            [_va_record(2, 1), _va_record(3, None, include_number=False)],
            (1, 2),
            ("None",),
        ),
        (
            "zero_number",
            [_va_record(2, 1), _va_record(3, 0)],
            (1, 2),
            ("0",),
        ),
        (
            "negative_number",
            [_va_record(2, 1), _va_record(3, -3)],
            (1, 2),
            ("-3",),
        ),
        (
            "non_mapping_record",
            [_va_record(2, 1), ["unexpected"]],
            (1,),
            ("unexpected",),
        ),
        (
            "non_mapping_data",
            [_va_record(2, 1), {"seq": 3, "type": "vintage_accepted", "data": "bad"}],
            (1,),
            ("bad",),
        ),
        (
            "removed_receipt_still_committed",
            [_va_record(2, 1)],
            (1, 2),
            ("2",),
        ),
        (
            "all_receipts_removed_still_committed",
            [],
            (1, 2),
            ("1", "2"),
        ),
        (
            "run_started_references_target",
            [
                _va_record(2, 1),
                {"seq": 3, "type": "run_started", "data": {"identity": {"vintage": 2}}},
            ],
            (1,),
            ("2",),
        ),
    ]

    for label, records, committed, forbidden in cases:
        decision = decide_snapshot_recovery(
            records, snapshots_dir, committed_vintages=committed
        )
        assert isinstance(decision, RefuseSnapshot), (label, decision)
        for token in forbidden:
            assert token not in decision.reason, (label, token, decision.reason)


def test_recovery_decision_allows_clean_publish_and_orphan_recovery(tmp_path: Path) -> None:
    from trada_fetch import (
        PublishSnapshot,
        RecoverAndPublishSnapshot,
        decide_snapshot_recovery,
    )

    snapshots_dir = tmp_path / "snapshots"
    snapshots_dir.mkdir()

    assert decide_snapshot_recovery([], snapshots_dir, committed_vintages=()) == PublishSnapshot(
        number=1
    )

    orphan_first = snapshots_dir / "vintage-1"
    orphan_first.mkdir()
    assert decide_snapshot_recovery(
        [], snapshots_dir, committed_vintages=()
    ) == RecoverAndPublishSnapshot(number=1, remove_dir=orphan_first)

    (snapshots_dir / "vintage-2").mkdir()
    valid_two = [_va_record(2, 1), _va_record(3, 2)]
    assert decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2)
    ) == PublishSnapshot(number=3)

    orphan_third = snapshots_dir / "vintage-3"
    orphan_third.mkdir()
    assert decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2)
    ) == RecoverAndPublishSnapshot(number=3, remove_dir=orphan_third)


@pytest.mark.parametrize(
    "case",
    ["duplicate", "text", "bool", "missing", "removed_receipt"],
)
def test_fetch_snapshot_refuses_and_preserves_committed_vintages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    committed_names = ("vintage-1", "vintage-2")
    before = {name: _folder_hash(snapshots_dir / name) for name in committed_names}
    assert all(before.values()) and before["vintage-1"] != before["vintage-2"]

    def mutate(records: list[dict[str, object]]) -> None:
        receipt = next(
            r
            for r in records
            if r["type"] == "vintage_accepted"
            and isinstance(r["data"], dict)
            and r["data"].get("number") == 2
        )
        data = receipt["data"]
        assert isinstance(data, dict)
        if case == "duplicate":
            data["number"] = 1
        elif case == "text":
            data["number"] = "2"
        elif case == "bool":
            data["number"] = True
        elif case == "missing":
            del data["number"]
        elif case == "removed_receipt":
            records.remove(receipt)
        else:
            raise AssertionError(case)

    _rewrite_ledger(env, mutate)
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)

    rc, out, err = _run_fetch_snapshot_cli(env)
    after = {name: _folder_hash(snapshots_dir / name) for name in committed_names}

    assert rc == 64, (case, rc, out, err)
    assert removed_paths == [], (case, removed_paths)
    assert after == before, (case, before, after)
    assert ledger_path.read_bytes() == ledger_before
    combined = out + err
    assert "refused:" in out, combined
    assert "Traceback" not in combined
    assert "True" not in combined
    assert "2" not in combined


def test_fetch_snapshot_refuses_invalid_vintages_file_without_removing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    committed_names = ("vintage-1", "vintage-2")
    before = {name: _folder_hash(snapshots_dir / name) for name in committed_names}

    def drop_second(records: list[dict[str, object]]) -> None:
        receipt = next(
            r
            for r in records
            if r["type"] == "vintage_accepted"
            and isinstance(r["data"], dict)
            and r["data"].get("number") == 2
        )
        records.remove(receipt)

    _rewrite_ledger(env, drop_second)
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    vintages_path.write_text("not = [valid toml\n", encoding="utf-8")

    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)

    rc, out, err = _run_fetch_snapshot_cli(env)
    after = {name: _folder_hash(snapshots_dir / name) for name in committed_names}

    assert rc == 64, (rc, out, err)
    assert removed_paths == []
    assert after == before
    assert "refused:" in out


def test_fetch_snapshot_recovers_genuine_interrupted_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    committed_names = ("vintage-1", "vintage-2")
    before = {name: _folder_hash(snapshots_dir / name) for name in committed_names}

    orphan = snapshots_dir / "vintage-3"
    orphan.mkdir()
    marker = orphan / "partial.txt"
    marker.write_text("interrupted publication\n", encoding="utf-8")
    marker.chmod(0o444)

    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)

    rc, out, err = _run_fetch_snapshot_cli(env)
    after = {name: _folder_hash(snapshots_dir / name) for name in committed_names}

    assert rc == 0, (rc, out, err)
    assert removed_paths == [orphan]
    assert after == before
    assert not marker.exists()
    assert (orphan / "manifest.json").is_file()
    assert (orphan / "report.json").is_file()

    ledger = Ledger(env.research, FixedClock(NOW))
    assert ledger.verify() == (True, "")
    numbers = [
        r["data"]["number"]
        for r in ledger.records()
        if r["type"] == "vintage_accepted"
    ]
    assert numbers == [1, 2, 3]
    report = json.loads((orphan / "report.json").read_text(encoding="utf-8"))
    assert report["vintage"] == 3
