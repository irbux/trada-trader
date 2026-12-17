"""Regression tests for snapshot recovery protection (trada-0016)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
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


def _folder_state(folder: Path) -> list[tuple[str, int, str | None]] | None:
    if not folder.is_dir():
        return None
    entries: list[tuple[str, int, str | None]] = []
    for path in sorted(folder.rglob("*")):
        st = path.lstat()
        mode = stat.S_IMODE(st.st_mode)
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        entries.append((path.relative_to(folder).as_posix(), mode, digest))
    return entries


def _folder_hash(folder: Path) -> str | None:
    state = _folder_state(folder)
    if state is None:
        return None
    return hashlib.sha256(canonical_dumps(state).encode("utf-8")).hexdigest()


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


def _truncate_ledger_before_receipt(env: Env, number: int) -> None:
    ledger = Ledger(env.research, FixedClock(NOW))
    raw_lines = ledger.path.read_text(encoding="utf-8").splitlines()
    keep: list[str] = []
    found = False
    for line in raw_lines:
        record = json.loads(line)
        if (
            record.get("type") == "vintage_accepted"
            and isinstance(record.get("data"), dict)
            and record["data"].get("number") == number
        ):
            found = True
            break
        keep.append(line)
    assert found, f"receipt {number} not found in ledger"
    ledger.path.write_text("".join(line + "\n" for line in keep), encoding="utf-8")
    assert ledger.verify() == (True, "")


def _trim_vintages_to_first(env: Env) -> None:
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    text = vintages_path.read_text(encoding="utf-8")
    marker = "\n[[entry]]\n"
    first = text.find(marker)
    second = text.find(marker, first + len(marker))
    assert first != -1 and second != -1
    vintages_path.write_text(text[:second] + "\n", encoding="utf-8")
    committed = tomllib.loads(vintages_path.read_text(encoding="utf-8"))["entry"]
    assert [entry["number"] for entry in committed] == [1]


def _run_fetch_snapshot_cli(env: Env, *extra_args: str) -> tuple[int, str, str]:
    return capture(
        cli.main,
        [
            "--config",
            str(env.repo / "config" / "trada.toml"),
            "fetch",
            "snapshot",
            "--registration",
            BT2,
            *extra_args,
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

    cases: list[tuple[str, list[object], tuple[int, ...], int | None, tuple[str, ...]]] = [
        (
            "duplicate_number",
            [_va_record(2, 1), _va_record(3, 1)],
            (1, 2),
            None,
            ("1", "2"),
        ),
        (
            "text_number",
            [_va_record(2, 1), _va_record(3, "BAD-SENTINEL")],
            (1, 2),
            None,
            ("BAD-SENTINEL",),
        ),
        (
            "bool_true_number",
            [_va_record(2, 1), _va_record(3, True)],
            (1, 2),
            None,
            ("True",),
        ),
        (
            "bool_false_number",
            [_va_record(2, 1), _va_record(3, False)],
            (1, 2),
            None,
            ("False",),
        ),
        (
            "missing_number",
            [_va_record(2, 1), _va_record(3, None, include_number=False)],
            (1, 2),
            None,
            ("None",),
        ),
        (
            "zero_number",
            [_va_record(2, 1), _va_record(3, 0)],
            (1, 2),
            None,
            ("0",),
        ),
        (
            "negative_number",
            [_va_record(2, 1), _va_record(3, -3)],
            (1, 2),
            None,
            ("-3",),
        ),
        (
            "non_mapping_record",
            [_va_record(2, 1), ["unexpected"]],
            (1,),
            None,
            ("unexpected",),
        ),
        (
            "non_mapping_data",
            [_va_record(2, 1), {"seq": 3, "type": "vintage_accepted", "data": "bad"}],
            (1,),
            None,
            ("bad",),
        ),
        (
            "receipt_gap_1_and_3",
            [_va_record(2, 1), _va_record(3, 3)],
            (1,),
            None,
            ("1", "2", "3"),
        ),
        (
            "receipt_gap_missing_1",
            [_va_record(2, 2)],
            (),
            None,
            ("1", "2"),
        ),
        (
            "removed_receipt_still_committed",
            [_va_record(2, 1)],
            (1, 2),
            None,
            ("2",),
        ),
        (
            "all_receipts_removed_still_committed",
            [],
            (1, 2),
            None,
            ("1", "2"),
        ),
        (
            "run_started_references_target",
            [
                _va_record(2, 1),
                {"seq": 3, "type": "run_started", "data": {"identity": {"vintage": 2}}},
            ],
            (1,),
            None,
            ("2",),
        ),
        (
            "existing_target_without_option",
            [_va_record(2, 1)],
            (1,),
            None,
            ("1", "2"),
        ),
        (
            "stale_local_and_ledger_with_true_n",
            [_va_record(2, 1)],
            (1,),
            2,
            ("1", "2"),
        ),
        (
            "missing_local_with_true_n",
            [_va_record(2, 1)],
            (),
            2,
            ("1", "2"),
        ),
        (
            "missing_local_with_n_1",
            [_va_record(2, 1)],
            (),
            1,
            ("1",),
        ),
        (
            "wrong_n_with_no_existing_target",
            [_va_record(2, 1), _va_record(3, 2)],
            (1, 2),
            1,
            ("1", "2", "3"),
        ),
    ]

    for label, records, committed, recover_unfinished, forbidden in cases:
        decision = decide_snapshot_recovery(
            records,
            snapshots_dir,
            committed_vintages=committed,
            recover_unfinished=recover_unfinished,
        )
        assert isinstance(decision, RefuseSnapshot), (label, decision)
        for token in forbidden:
            assert token not in decision.reason, (label, token, decision.reason)
        if label == "existing_target_without_option":
            assert "--recover-unfinished" in decision.reason


def test_recovery_decision_allows_clean_publish_and_orphan_recovery(tmp_path: Path) -> None:
    from trada_fetch import (
        PublishSnapshot,
        RecoverAndPublishSnapshot,
        RefuseSnapshot,
        decide_snapshot_recovery,
    )

    snapshots_dir = tmp_path / "snapshots"
    snapshots_dir.mkdir()

    assert decide_snapshot_recovery([], snapshots_dir, committed_vintages=()) == PublishSnapshot(
        number=1
    )
    assert decide_snapshot_recovery(
        [], snapshots_dir, committed_vintages=(), recover_unfinished=0
    ) == PublishSnapshot(number=1)

    orphan_first = snapshots_dir / "vintage-1"
    orphan_first.mkdir()
    missing_opt_first = decide_snapshot_recovery([], snapshots_dir, committed_vintages=())
    assert isinstance(missing_opt_first, RefuseSnapshot)
    assert "--recover-unfinished" in missing_opt_first.reason
    assert decide_snapshot_recovery(
        [], snapshots_dir, committed_vintages=(), recover_unfinished=0
    ) == RecoverAndPublishSnapshot(number=1, remove_dir=orphan_first)

    (snapshots_dir / "vintage-2").mkdir()
    valid_two = [_va_record(2, 1), _va_record(3, 2)]
    assert decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2)
    ) == PublishSnapshot(number=3)
    assert decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2), recover_unfinished=2
    ) == PublishSnapshot(number=3)

    orphan_third = snapshots_dir / "vintage-3"
    orphan_third.mkdir()
    missing_opt_third = decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2)
    )
    assert isinstance(missing_opt_third, RefuseSnapshot)
    assert "--recover-unfinished" in missing_opt_third.reason
    assert decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2), recover_unfinished=2
    ) == RecoverAndPublishSnapshot(number=3, remove_dir=orphan_third)


def test_remove_tree_preserves_hard_linked_file_mode_and_bytes(tmp_path: Path) -> None:
    committed_dir = tmp_path / "vintage-2"
    committed_dir.mkdir()
    committed_file = committed_dir / "calendar.json"
    committed_file.write_bytes(b'{"calendar":"xnys"}\n')
    committed_file.chmod(0o444)

    orphan_dir = tmp_path / "vintage-3"
    orphan_sub = orphan_dir / "nested"
    orphan_sub.mkdir(parents=True)
    os.link(committed_file, orphan_dir / "calendar.json")
    nested_file = orphan_sub / "partial.txt"
    nested_file.write_text("partial\n", encoding="utf-8")
    nested_file.chmod(0o444)
    orphan_sub.chmod(0o555)

    trada_fetch._remove_tree(orphan_dir)

    assert not orphan_dir.exists()
    assert committed_file.read_bytes() == b'{"calendar":"xnys"}\n'
    assert stat.S_IMODE(committed_file.lstat().st_mode) == 0o444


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


@pytest.mark.parametrize("local_vintages", ["stale_v1", "missing"])
def test_fetch_snapshot_refuses_stale_or_missing_vintages_with_earlier_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, local_vintages: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    committed_names = ("vintage-1", "vintage-2")
    before_state = {name: _folder_state(snapshots_dir / name) for name in committed_names}
    assert all(before_state.values())

    _truncate_ledger_before_receipt(env, 2)
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    if local_vintages == "stale_v1":
        _trim_vintages_to_first(env)
    else:
        vintages_path.unlink()

    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)

    rc_no_opt, out_no_opt, err_no_opt = _run_fetch_snapshot_cli(env)
    assert rc_no_opt == 64, (local_vintages, rc_no_opt, out_no_opt, err_no_opt)
    assert "--recover-unfinished" in out_no_opt
    assert removed_paths == []
    assert {name: _folder_state(snapshots_dir / name) for name in committed_names} == before_state
    assert ledger_path.read_bytes() == ledger_before

    rc_with_opt, out_with_opt, err_with_opt = _run_fetch_snapshot_cli(
        env, "--recover-unfinished", "2"
    )
    assert rc_with_opt == 64, (local_vintages, rc_with_opt, out_with_opt, err_with_opt)
    assert "refused:" in out_with_opt
    assert "2" not in (out_with_opt + err_with_opt)
    assert removed_paths == []
    assert {name: _folder_state(snapshots_dir / name) for name in committed_names} == before_state
    assert ledger_path.read_bytes() == ledger_before


@pytest.mark.parametrize(
    ("kind", "content"),
    [
        ("syntax", "not = [valid toml\n"),
        ("long_integer", f"x = {'9' * 4500}\n"),
        ("deep_array", f"x = {'[' * 600}{']' * 600}\n"),
    ],
)
def test_fetch_snapshot_refuses_invalid_vintages_file_without_removing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str, content: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    committed_names = ("vintage-1", "vintage-2")
    before = {name: _folder_state(snapshots_dir / name) for name in committed_names}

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
    vintages_path.write_text(content, encoding="utf-8")

    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)

    rc, out, err = _run_fetch_snapshot_cli(env)
    after = {name: _folder_state(snapshots_dir / name) for name in committed_names}

    assert rc == 64, (kind, rc, out, err)
    assert removed_paths == []
    assert after == before
    assert "refused:" in out
    assert "Traceback" not in (out + err)


def test_fetch_snapshot_refuses_receipt_gap_before_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    _trim_vintages_to_first(env)

    def make_gap(records: list[dict[str, object]]) -> None:
        receipt = next(
            r
            for r in records
            if r["type"] == "vintage_accepted"
            and isinstance(r["data"], dict)
            and r["data"].get("number") == 2
        )
        data = receipt["data"]
        assert isinstance(data, dict)
        data["number"] = 3

    _rewrite_ledger(env, make_gap)
    orphan = snapshots_dir / "vintage-4"
    orphan.mkdir()
    (orphan / "partial.txt").write_text("orphan\n", encoding="utf-8")

    tracked = ("vintage-1", "vintage-2", "vintage-4")
    before = {name: _folder_state(snapshots_dir / name) for name in tracked}
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)

    for extra in ((), ("--recover-unfinished", "3"), ("--recover-unfinished", "1")):
        rc, out, err = _run_fetch_snapshot_cli(env, *extra)
        assert rc == 64, (extra, rc, out, err)
        assert "refused:" in out
        assert "3" not in (out + err)
        assert removed_paths == []
        assert {name: _folder_state(snapshots_dir / name) for name in tracked} == before
        assert ledger_path.read_bytes() == ledger_before


def test_fetch_snapshot_recovers_genuine_interrupted_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    committed_names = ("vintage-1", "vintage-2")
    before = {name: _folder_state(snapshots_dir / name) for name in committed_names}

    orphan = snapshots_dir / "vintage-3"
    orphan.mkdir()
    marker = orphan / "partial.txt"
    marker.write_text("interrupted publication\n", encoding="utf-8")
    marker.chmod(0o444)
    orphan_before = _folder_state(orphan)

    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)

    rc_no_opt, out_no_opt, err_no_opt = _run_fetch_snapshot_cli(env)
    assert rc_no_opt == 64, (rc_no_opt, out_no_opt, err_no_opt)
    assert "--recover-unfinished" in out_no_opt
    assert removed_paths == []
    assert _folder_state(orphan) == orphan_before
    assert {name: _folder_state(snapshots_dir / name) for name in committed_names} == before

    for wrong_n in ("1", "3"):
        rc_wrong, out_wrong, err_wrong = _run_fetch_snapshot_cli(
            env, "--recover-unfinished", wrong_n
        )
        assert rc_wrong == 64, (wrong_n, rc_wrong, out_wrong, err_wrong)
        assert "refused:" in out_wrong
        assert removed_paths == []
        assert _folder_state(orphan) == orphan_before
        assert {name: _folder_state(snapshots_dir / name) for name in committed_names} == before

    rc, out, err = _run_fetch_snapshot_cli(env, "--recover-unfinished", "2")
    after = {name: _folder_state(snapshots_dir / name) for name in committed_names}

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


def test_fetch_snapshot_recovery_preserves_hard_linked_committed_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    committed_names = ("vintage-1", "vintage-2")
    before = {name: _folder_state(snapshots_dir / name) for name in committed_names}

    committed_cal = snapshots_dir / "vintage-2" / "calendar.json"
    cal_bytes = committed_cal.read_bytes()
    cal_stat_before = committed_cal.lstat()
    assert stat.S_IMODE(cal_stat_before.st_mode) == 0o444

    orphan = snapshots_dir / "vintage-3"
    orphan.mkdir()
    os.link(committed_cal, orphan / "calendar.json")

    rc, out, err = _run_fetch_snapshot_cli(env, "--recover-unfinished", "2")
    assert rc == 0, (rc, out, err)

    cal_stat_after = committed_cal.lstat()
    assert stat.S_IMODE(cal_stat_after.st_mode) == 0o444
    assert committed_cal.read_bytes() == cal_bytes
    assert cal_stat_after.st_ino == cal_stat_before.st_ino
    assert {name: _folder_state(snapshots_dir / name) for name in committed_names} == before
    assert (orphan / "manifest.json").is_file()


def test_fetch_snapshot_refusal_creates_no_snapshots_dir_or_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    assert not snapshots_dir.exists()

    ledger = Ledger(env.research, FixedClock(NOW))
    ledger.append(
        "vintage_accepted",
        {
            "number": "1",
            "snapshot_digest": "sha256:bad",
            "acceptance_report_digest": "sha256:bad",
            "scope": "train-1",
        },
    )
    assert ledger.verify() == (True, "")

    rc, out, err = _run_fetch_snapshot_cli(env)
    assert rc == 64, (rc, out, err)
    assert "refused:" in out
    assert not snapshots_dir.exists()
    assert not (snapshots_dir / ".allocate.lock").exists()


def test_fetch_snapshot_recover_unfinished_first_publication_and_option_edges(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    assert not vintages_path.exists()

    rc_check, out_check, err_check = capture(
        cli.main,
        [
            "--config",
            str(env.repo / "config" / "trada.toml"),
            "fetch",
            "check",
            "--registration",
            BT2,
            "--recover-unfinished",
            "0",
        ],
    )
    assert rc_check == 64, (rc_check, out_check, err_check)

    rc_neg, out_neg, err_neg = _run_fetch_snapshot_cli(env, "--recover-unfinished", "-1")
    assert rc_neg == 64, (rc_neg, out_neg, err_neg)

    rc_wrong_no_dir, out_wrong_no_dir, err_wrong_no_dir = _run_fetch_snapshot_cli(
        env, "--recover-unfinished", "1"
    )
    assert rc_wrong_no_dir == 64, (rc_wrong_no_dir, out_wrong_no_dir, err_wrong_no_dir)
    assert not (env.research / "snapshots").exists()

    orphan = env.research / "snapshots" / "vintage-1"
    orphan.mkdir(parents=True)
    marker = orphan / "partial.txt"
    marker.write_text("interrupted first\n", encoding="utf-8")
    marker.chmod(0o444)

    rc_no_opt, out_no_opt, err_no_opt = _run_fetch_snapshot_cli(env)
    assert rc_no_opt == 64, (rc_no_opt, out_no_opt, err_no_opt)
    assert "--recover-unfinished" in out_no_opt
    assert marker.read_text(encoding="utf-8") == "interrupted first\n"

    rc_zero, out_zero, err_zero = _run_fetch_snapshot_cli(env, "--recover-unfinished", "0")
    assert rc_zero == 0, (rc_zero, out_zero, err_zero)
    assert not marker.exists()
    assert (orphan / "manifest.json").is_file()

