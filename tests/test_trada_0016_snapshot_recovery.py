"""Regression tests for snapshot recovery protection (trada-0016)."""

from __future__ import annotations

import errno
import fcntl
import hashlib
import inspect
import json
import os
import shutil
import stat
import subprocess
import sys
import tomllib
import uuid
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import trada.cli as cli
import trada_fetch
import trada_fetch.acceptance
from tests.support.bt002 import (
    BT2,
    CAL,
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
from trada.prereg import load_vintages
from trada.research.guard import _verify_snapshot
from trada.research.ledger import Ledger, LedgerError, init_ledger

FolderEntry = tuple[str, int, int, str | None, str | None]
FolderState = tuple[int, int, list[FolderEntry]]


def _folder_state(folder: Path) -> FolderState | None:
    if not folder.exists() and not folder.is_symlink():
        return None
    root_st = folder.lstat()
    entries: list[FolderEntry] = []
    if stat.S_ISDIR(root_st.st_mode):
        for path in sorted(folder.rglob("*")):
            st = path.lstat()
            mode = stat.S_IMODE(st.st_mode)
            link_target = os.readlink(path) if stat.S_ISLNK(st.st_mode) else None
            digest = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if stat.S_ISREG(st.st_mode)
                else None
            )
            entries.append((path.relative_to(folder).as_posix(), mode, st.st_ino, link_target, digest))
    return (stat.S_IMODE(root_st.st_mode), root_st.st_ino, entries)


def _snapshots_state(snapshots_dir: Path) -> dict[str, FolderState | None]:
    if not snapshots_dir.is_dir():
        return {}
    return {
        child.name: _folder_state(child)
        for child in sorted(snapshots_dir.iterdir())
        if child.name != ".allocate.lock"
    }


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


def _spy_remove_tree(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    removed_paths: list[Path] = []
    real_remove_tree = trada_fetch._remove_tree

    def spy_remove_tree(path: Path) -> None:
        removed_paths.append(path)
        real_remove_tree(path)

    monkeypatch.setattr(trada_fetch, "_remove_tree", spy_remove_tree)
    return removed_paths


def test_recovery_decision_refuses_bad_ledger_and_committed_conflicts(tmp_path: Path) -> None:
    from trada_fetch import RefuseSnapshot, decide_snapshot_recovery

    assert not hasattr(trada_fetch, "RecoverAndPublishSnapshot")
    assert "recover_unfinished" not in inspect.signature(decide_snapshot_recovery).parameters
    assert "recover_unfinished" not in inspect.signature(trada_fetch.main).parameters

    snapshots_dir = tmp_path / "snapshots"
    snapshots_dir.mkdir()
    (snapshots_dir / "vintage-1").mkdir()
    (snapshots_dir / "vintage-2").mkdir()

    cases: list[tuple[str, list[object], tuple[object, ...], tuple[str, ...]]] = [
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
            "receipt_gap_1_and_3",
            [_va_record(2, 1), _va_record(3, 3)],
            (1,),
            ("1", "2", "3"),
        ),
        (
            "receipt_gap_missing_1",
            [_va_record(2, 2)],
            (),
            ("1", "2"),
        ),
        (
            "committed_gap_1_and_3",
            [_va_record(2, 1), _va_record(3, 2), _va_record(4, 3)],
            (1, 3),
            ("1", "2", "3"),
        ),
        (
            "committed_duplicate",
            [_va_record(2, 1)],
            (1, 1),
            ("1",),
        ),
        (
            "committed_bool",
            [_va_record(2, 1)],
            (True,),
            ("True",),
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
        (
            "existing_target_folder",
            [_va_record(2, 1)],
            (1,),
            ("1", "2", "--recover-unfinished"),
        ),
    ]

    for label, records, committed, forbidden in cases:
        decision = decide_snapshot_recovery(
            records,
            snapshots_dir,
            committed_vintages=committed,  # type: ignore[arg-type]
        )
        assert isinstance(decision, RefuseSnapshot), (label, decision)
        for token in forbidden:
            assert token not in decision.reason, (label, token, decision.reason)
        if label == "existing_target_folder":
            assert "docs/price-cache.md" in decision.reason


def test_recovery_decision_allows_clean_publish_and_refuses_existing_target(tmp_path: Path) -> None:
    from trada_fetch import PublishSnapshot, RefuseSnapshot, decide_snapshot_recovery

    snapshots_dir = tmp_path / "snapshots"
    snapshots_dir.mkdir()

    assert decide_snapshot_recovery([], snapshots_dir, committed_vintages=()) == PublishSnapshot(
        number=1
    )

    existing_first = snapshots_dir / "vintage-1"
    existing_first.mkdir()
    refused_first = decide_snapshot_recovery([], snapshots_dir, committed_vintages=())
    assert isinstance(refused_first, RefuseSnapshot)
    assert "docs/price-cache.md" in refused_first.reason
    assert "--recover-unfinished" not in refused_first.reason
    assert "1" not in refused_first.reason

    (snapshots_dir / "vintage-2").mkdir()
    valid_two = [_va_record(2, 1), _va_record(3, 2)]
    assert decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2)
    ) == PublishSnapshot(number=3)

    existing_third = snapshots_dir / "vintage-3"
    existing_third.mkdir()
    refused_third = decide_snapshot_recovery(
        valid_two, snapshots_dir, committed_vintages=(1, 2)
    )
    assert isinstance(refused_third, RefuseSnapshot)
    assert "docs/price-cache.md" in refused_third.reason
    assert "--recover-unfinished" not in refused_third.reason
    assert "3" not in refused_third.reason


def test_recovery_decision_huge_gap_uses_bounded_memory(tmp_path: Path) -> None:
    script = """
import resource
from pathlib import Path
from trada_fetch import RefuseSnapshot, decide_snapshot_recovery

soft, hard = resource.getrlimit(resource.RLIMIT_AS)
cap = 256 * 1024 * 1024
limit = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
resource.setrlimit(resource.RLIMIT_AS, (limit, hard))

snapshots_dir = Path(r"{snapshots_dir}")
d1 = decide_snapshot_recovery(
    [
        {{"seq": 2, "type": "vintage_accepted", "data": {{"number": 1}}}},
        {{"seq": 3, "type": "vintage_accepted", "data": {{"number": 20261217}}}},
    ],
    snapshots_dir,
    committed_vintages=(1,),
)
assert isinstance(d1, RefuseSnapshot), d1
assert "20261217" not in d1.reason

d2 = decide_snapshot_recovery(
    [
        {{"seq": 2, "type": "vintage_accepted", "data": {{"number": 1}}}},
    ],
    snapshots_dir,
    committed_vintages=(1, 20261217),
)
assert isinstance(d2, RefuseSnapshot), d2
assert "20261217" not in d2.reason
""".format(snapshots_dir=tmp_path / "snapshots")

    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, (proc.returncode, proc.stdout, proc.stderr)


def test_remove_tree_preserves_hard_linked_file_mode_and_bytes(tmp_path: Path) -> None:
    committed_dir = tmp_path / "vintage-2"
    committed_dir.mkdir()
    committed_file = committed_dir / "calendar.json"
    committed_file.write_bytes(b'{"calendar":"xnys"}\n')
    committed_file.chmod(0o444)

    staging_dir = tmp_path / ".staging-test"
    staging_sub = staging_dir / "nested"
    staging_sub.mkdir(parents=True)
    os.link(committed_file, staging_dir / "calendar.json")
    nested_file = staging_sub / "partial.txt"
    nested_file.write_text("partial\n", encoding="utf-8")
    nested_file.chmod(0o444)
    staging_sub.chmod(0o555)

    trada_fetch._remove_tree(staging_dir)

    assert not staging_dir.exists()
    assert committed_file.read_bytes() == b'{"calendar":"xnys"}\n'
    assert stat.S_IMODE(committed_file.lstat().st_mode) == 0o444


@pytest.mark.parametrize(
    "state",
    [
        "normal_ledger",
        "old_vintages_earlier_ledger",
        "missing_vintages",
        "committed_symlink_to_target",
        "target_hard_link_to_committed",
    ],
)
def test_fetch_snapshot_refuses_existing_target_without_changing_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"

    if state == "normal_ledger":
        target = snapshots_dir / "vintage-3"
        target.mkdir()
        marker = target / "partial.txt"
        marker.write_text("unfinished publication\n", encoding="utf-8")
        marker.chmod(0o444)
    elif state == "old_vintages_earlier_ledger":
        _truncate_ledger_before_receipt(env, 2)
        _trim_vintages_to_first(env)
    elif state == "missing_vintages":
        _truncate_ledger_before_receipt(env, 2)
        vintages_path.unlink()
    elif state == "committed_symlink_to_target":
        committed_spy = snapshots_dir / "vintage-2" / "bars" / "SPY.csv"
        spy_bytes = committed_spy.read_bytes()
        target_bars = snapshots_dir / "vintage-3" / "bars"
        target_bars.mkdir(parents=True)
        target_spy = target_bars / "SPY.csv"
        target_spy.write_bytes(spy_bytes)
        target_spy.chmod(0o444)
        committed_spy.unlink()
        os.symlink("../../vintage-3/bars/SPY.csv", committed_spy)
    elif state == "target_hard_link_to_committed":
        committed_cal = snapshots_dir / "vintage-2" / "calendar.json"
        target = snapshots_dir / "vintage-3"
        target.mkdir()
        os.link(committed_cal, target / "calendar.json")
    else:
        raise AssertionError(state)

    before_all = _snapshots_state(snapshots_dir)
    assert before_all
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()
    removed_paths = _spy_remove_tree(monkeypatch)

    rc, out, err = _run_fetch_snapshot_cli(env)
    after_all = _snapshots_state(snapshots_dir)

    assert rc == 64, (state, rc, out, err)
    assert removed_paths == [], (state, removed_paths)
    assert after_all == before_all, (state, before_all, after_all)
    assert ledger_path.read_bytes() == ledger_before
    combined = out + err
    assert "refused:" in out, combined
    if state == "committed_symlink_to_target":
        assert "symbolic link" in out, combined
    else:
        assert "docs/price-cache.md" in out, combined
    assert "--recover-unfinished" not in combined
    assert "Traceback" not in combined
    for digit in ("1", "2", "3"):
        assert digit not in combined, (state, digit, combined)


def test_fetch_snapshot_rejects_removed_recover_unfinished_option(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    rc, out, err = _run_fetch_snapshot_cli(env, "--recover-unfinished", "0")
    assert rc == 64, (rc, out, err)
    assert "unrecognized arguments: --recover-unfinished" in err
    assert not (env.research / "snapshots").exists()


@pytest.mark.parametrize("initial_vintages", ["missing", "zero_byte", "empty_entries"])
def test_fetch_snapshot_normal_publication_and_empty_vintages_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_vintages: str
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    if initial_vintages == "missing":
        assert not vintages_path.exists()
    elif initial_vintages == "zero_byte":
        vintages_path.write_bytes(b"")
    elif initial_vintages == "empty_entries":
        vintages_path.write_text(
            f'schema = "trada/prereg-vintages/1"\nregistration = "{BT2}"\n',
            encoding="utf-8",
        )
    else:
        raise AssertionError(initial_vintages)

    rc1, out1, err1 = _run_fetch_snapshot_cli(env)
    assert rc1 == 0, (initial_vintages, rc1, out1, err1)
    v1_dir = env.research / "snapshots" / "vintage-1"
    assert (v1_dir / "manifest.json").is_file()
    assert (v1_dir / "report.json").is_file()
    v1_state = _folder_state(v1_dir)

    # Commit vintage 1 and publish the next vintage cleanly.
    entry_start = out1.index("[[entry]]")
    entry_text = (
        out1[entry_start:]
        .replace('"<owner>"', '"irbux"')
        .replace('"<YYYY-MM-DD>"', '"2026-12-17"')
        .replace('"<owner reason>"', '"initial"')
    )
    vintages_path.write_text(
        f'schema = "trada/prereg-vintages/1"\nregistration = "{BT2}"\n\n{entry_text}',
        encoding="utf-8",
    )
    _prepare_new_bars(env, monkeypatch, "0.50")

    rc2, out2, err2 = _run_fetch_snapshot_cli(env)
    assert rc2 == 0, (initial_vintages, rc2, out2, err2)
    v2_dir = env.research / "snapshots" / "vintage-2"
    assert (v2_dir / "manifest.json").is_file()
    assert (v2_dir / "report.json").is_file()
    assert _folder_state(v1_dir) == v1_state

    ledger = Ledger(env.research, FixedClock(NOW))
    assert ledger.verify() == (True, "")
    numbers = [r["data"]["number"] for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert numbers == [1, 2]


@pytest.mark.parametrize("initial_vintages", ["missing", "zero_byte", "empty_entries"])
def test_fetch_snapshot_refuses_existing_first_target_for_all_empty_vintages_forms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, initial_vintages: str
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    if initial_vintages == "zero_byte":
        vintages_path.write_bytes(b"")
    elif initial_vintages == "empty_entries":
        vintages_path.write_text(
            f'schema = "trada/prereg-vintages/1"\nregistration = "{BT2}"\n',
            encoding="utf-8",
        )

    snapshots_dir = env.research / "snapshots"
    orphan = snapshots_dir / "vintage-1"
    orphan.mkdir(parents=True)
    marker = orphan / "partial.txt"
    marker.write_text("interrupted first\n", encoding="utf-8")
    marker.chmod(0o444)
    before_all = _snapshots_state(snapshots_dir)
    removed_paths = _spy_remove_tree(monkeypatch)

    rc, out, err = _run_fetch_snapshot_cli(env)
    assert rc == 64, (initial_vintages, rc, out, err)
    assert removed_paths == []
    assert _snapshots_state(snapshots_dir) == before_all
    assert "docs/price-cache.md" in out
    assert "1" not in (out + err)


@pytest.mark.parametrize(
    "case",
    ["duplicate", "text", "bool", "missing", "removed_receipt", "gap"],
)
def test_fetch_snapshot_refuses_malformed_or_gapped_receipts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    if case == "gap":
        _trim_vintages_to_first(env)
        orphan = snapshots_dir / "vintage-4"
        orphan.mkdir()
        (orphan / "partial.txt").write_text("orphan\n", encoding="utf-8")

    before_all = _snapshots_state(snapshots_dir)
    assert before_all["vintage-1"] != before_all["vintage-2"]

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
        elif case == "gap":
            data["number"] = 3
        else:
            raise AssertionError(case)

    _rewrite_ledger(env, mutate)
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()
    removed_paths = _spy_remove_tree(monkeypatch)

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert rc == 64, (case, rc, out, err)
    assert removed_paths == [], (case, removed_paths)
    assert _snapshots_state(snapshots_dir) == before_all
    assert ledger_path.read_bytes() == ledger_before
    combined = out + err
    assert "refused:" in out, combined
    assert "Traceback" not in combined
    assert "True" not in combined
    for digit in ("2", "3", "4"):
        assert digit not in combined, (case, digit, combined)


def test_fetch_snapshot_refuses_huge_receipt_number_without_memory_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    _trim_vintages_to_first(env)

    def make_huge_gap(records: list[dict[str, object]]) -> None:
        receipt = next(
            r
            for r in records
            if r["type"] == "vintage_accepted"
            and isinstance(r["data"], dict)
            and r["data"].get("number") == 2
        )
        data = receipt["data"]
        assert isinstance(data, dict)
        data["number"] = 20261217

    _rewrite_ledger(env, make_huge_gap)
    before_all = _snapshots_state(snapshots_dir)
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    runner = f"""
import resource, sys
import trada.cli as cli

soft, hard = resource.getrlimit(resource.RLIMIT_AS)
cap = 256 * 1024 * 1024
limit = cap if hard == resource.RLIM_INFINITY else min(cap, hard)
resource.setrlimit(resource.RLIMIT_AS, (limit, hard))

sys.exit(
    cli.main([
        "--config", {str(env.repo / "config" / "trada.toml")!r},
        "fetch", "snapshot", "--registration", {BT2!r},
    ])
)
"""
    sub_env = dict(os.environ)
    proc = subprocess.run(
        [sys.executable, "-c", runner],
        env=sub_env,
        capture_output=True,
        text=True,
        check=False,
    )

    assert proc.returncode == 64, (proc.returncode, proc.stdout, proc.stderr)
    assert "refused:" in proc.stdout
    assert "MemoryError" not in (proc.stdout + proc.stderr)
    assert "20261217" not in (proc.stdout + proc.stderr)
    assert _snapshots_state(snapshots_dir) == before_all
    assert ledger_path.read_bytes() == ledger_before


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
    before_all = _snapshots_state(snapshots_dir)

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
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()
    removed_paths = _spy_remove_tree(monkeypatch)

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert rc == 64, (kind, rc, out, err)
    assert removed_paths == []
    assert _snapshots_state(snapshots_dir) == before_all
    assert ledger_path.read_bytes() == ledger_before
    assert "refused:" in out
    assert "Traceback" not in (out + err)
    assert "999999" not in (out + err)


@pytest.mark.parametrize(
    ("kind", "content", "expected_exc"),
    [
        ("syntax", "not = [valid toml\n", None),
        ("long_integer", f"x = {'9' * 4500}\n", "ValueError"),
        ("deep_array", f"x = {'[' * 600}{']' * 600}\n", "RecursionError"),
    ],
)
def test_unrelated_commands_keep_base_toml_errors(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    content: str,
    expected_exc: str | None,
) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    work = tmp_path / f"work-{kind}"
    prereg_dir = work / "prereg"
    cfg_dir = work / "config"
    research_dir = work / "research"
    cache_dir = work / "cache"
    for d in (prereg_dir, cfg_dir, research_dir, cache_dir):
        d.mkdir(parents=True)
    cfg_path = cfg_dir / "trada.toml"
    cfg_path.write_text((repo_root / "config" / "trada.toml").read_text(encoding="utf-8"), encoding="utf-8")
    (cfg_dir / "limits.toml").write_text(
        (repo_root / "config" / "limits.toml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    bad_prereg = prereg_dir / "bad-reg.toml"
    bad_prereg.write_text(content, encoding="utf-8")

    fixture = work / "fixture.json"
    fixture.write_text(
        json.dumps(
            {
                "schema": "trada/synthetic/1",
                "seed": 7,
                "symbols": ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"],
                "base_price": "100",
                "drift_bps": "2",
                "vol_bps": "50",
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research_dir))
    monkeypatch.setenv("TRADA_CACHE_DIR", str(cache_dir))
    monkeypatch.setenv("TRADA_PREREG_DIR", str(prereg_dir))
    monkeypatch.setenv("TRADA_CONFIG", str(cfg_path))

    fetch_bars_rc, fetch_bars_out, fetch_bars_err = capture(
        cli.main,
        ["--config", str(cfg_path), "fetch", "bars", "--registration", "bad-reg"],
    )
    fetch_check_rc, fetch_check_out, fetch_check_err = capture(
        cli.main,
        ["--config", str(cfg_path), "fetch", "check", "--registration", "bad-reg"],
    )
    init_rc, init_out, init_err = capture(
        cli.main,
        ["--config", str(cfg_path), "research", "--prereg", str(bad_prereg), "init"],
    )
    synth_rc, synth_out, synth_err = capture(
        cli.main,
        [
            "--config",
            str(cfg_path),
            "backtest",
            "--prereg",
            str(bad_prereg),
            "--synthetic",
            str(fixture),
            "--start",
            "2007-01-03",
            "--end",
            "2008-06-30",
            "--variant",
            "1",
        ],
    )
    guarded_rc, guarded_out, guarded_err = capture(
        cli.main,
        [
            "--config",
            str(cfg_path),
            "backtest",
            "--prereg",
            str(bad_prereg),
            "--window",
            "train-1",
        ],
    )

    if expected_exc is None:
        assert fetch_bars_rc == 64
        assert fetch_bars_out.startswith("refused: the registration is missing or invalid:")
        assert "not valid TOML:" in fetch_bars_out
        assert fetch_bars_err == ""

        assert fetch_check_rc == 64
        assert fetch_check_out.startswith("refused: the registration is missing or invalid:")
        assert "not valid TOML:" in fetch_check_out
        assert fetch_check_err == ""

        assert init_rc == 64
        assert init_out == ""
        assert init_err.startswith("registration error:")
        assert "not valid TOML:" in init_err

        assert synth_rc == 64
        assert synth_out == ""
        assert synth_err.startswith("registration error:")
        assert "not valid TOML:" in synth_err

        assert guarded_rc == 64
        assert guarded_out == ""
        assert guarded_err.startswith("refused:")
        assert "not valid TOML:" in guarded_err
    else:
        expected_prefix = f"internal error: {expected_exc}:"

        assert fetch_bars_rc == 1, (kind, fetch_bars_rc, fetch_bars_out, fetch_bars_err)
        assert fetch_bars_out == ""
        assert fetch_bars_err.startswith(expected_prefix), fetch_bars_err

        assert fetch_check_rc == 1, (kind, fetch_check_rc, fetch_check_out, fetch_check_err)
        assert fetch_check_out == ""
        assert fetch_check_err.startswith(expected_prefix), fetch_check_err

        assert init_rc == 1, (kind, init_rc, init_out, init_err)
        assert init_out == ""
        assert init_err.startswith(expected_prefix), init_err

        assert synth_rc == 1, (kind, synth_rc, synth_out, synth_err)
        assert synth_out == ""
        assert synth_err.startswith(expected_prefix), synth_err

        assert guarded_rc == 64, (kind, guarded_rc, guarded_out, guarded_err)
        assert guarded_out == ""
        assert guarded_err.startswith("refused:")
        assert "not valid TOML:" not in guarded_err


def _verify_committed_vintage(env: Env, number: int) -> None:
    vintages = load_vintages(env.prereg_dir / f"{BT2}.vintages.toml")
    entry = next(e for e in vintages.entries if e.number == number)
    _verify_snapshot(env.research / "snapshots" / f"vintage-{number}", entry, CAL)


def _all_relative_paths(root: Path) -> set[str]:
    if not root.exists():
        return set()
    return {path.relative_to(root).as_posix() for path in root.rglob("*")}


def test_ledger_lock_refuses_symbolic_link(tmp_path: Path) -> None:
    research = tmp_path / "research"
    research.mkdir()
    init_ledger(research, FixedClock(NOW), BT2, "sha256:00")

    ledger = Ledger(research, FixedClock(NOW))
    ledger_before = ledger.path.read_bytes()
    extra_target = research / "snapshots" / "vintage-2" / "bars" / "EXTRA.csv"
    extra_target.parent.mkdir(parents=True)
    lock_path = ledger.dir / ".lock"
    if lock_path.exists() or lock_path.is_symlink():
        lock_path.unlink()
    os.symlink(extra_target, lock_path)

    with pytest.raises(LedgerError) as exc_info:
        ledger.append("fetch", {"generation_id": "g1", "generation_digest": "sha256:11"})

    message = str(exc_info.value)
    assert "EXTRA.csv" not in message
    assert str(research) not in message
    assert not extra_target.exists()
    assert ledger.path.read_bytes() == ledger_before


def test_fetch_snapshot_refuses_ledger_lock_symlink_without_changing_vintage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    v2_dir = snapshots_dir / "vintage-2"
    v2_before = _folder_state(v2_dir)
    extra_target = v2_dir / "bars" / "EXTRA.csv"
    assert not extra_target.exists()

    lock_path = env.research / "ledger" / ".lock"
    if lock_path.exists() or lock_path.is_symlink():
        lock_path.unlink()
    os.symlink("../snapshots/vintage-2/bars/EXTRA.csv", lock_path)

    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert rc == 64, (rc, out, err)
    assert not extra_target.exists()
    assert _folder_state(v2_dir) == v2_before
    _verify_committed_vintage(env, 2)
    assert ledger_path.read_bytes() == ledger_before
    assert not (snapshots_dir / "vintage-3").exists()
    assert not list(snapshots_dir.glob(".staging-*"))
    combined = out + err
    assert "refused:" in out, combined
    assert "EXTRA.csv" not in combined
    assert "Traceback" not in combined


@pytest.mark.parametrize("timing", ["pre_check", "between_checks"])
def test_fetch_snapshot_refuses_old_allocate_lock_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timing: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    v2_dir = snapshots_dir / "vintage-2"
    v2_before = _folder_state(v2_dir)
    extra_target = v2_dir / "bars" / "EXTRA.csv"
    assert not extra_target.exists()

    old_lock = snapshots_dir / ".allocate.lock"
    link_target = "vintage-2/bars/EXTRA.csv"
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    if timing == "pre_check":
        if old_lock.exists() or old_lock.is_symlink():
            old_lock.unlink()
        os.symlink(link_target, old_lock)
    else:
        real_eval = trada_fetch._evaluate_snapshot_decision
        calls = 0

        def eval_and_add_lock_link(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            result = real_eval(*args, **kwargs)
            if calls == 1:
                if old_lock.exists() or old_lock.is_symlink():
                    old_lock.unlink()
                os.symlink(link_target, old_lock)
            return result

        monkeypatch.setattr(trada_fetch, "_evaluate_snapshot_decision", eval_and_add_lock_link)

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert rc == 64, (timing, rc, out, err)
    assert not extra_target.exists()
    assert _folder_state(v2_dir) == v2_before
    _verify_committed_vintage(env, 2)
    assert old_lock.is_symlink()
    assert os.readlink(old_lock) == link_target
    assert ledger_path.read_bytes() == ledger_before
    assert not (snapshots_dir / "vintage-3").exists()
    assert not list(snapshots_dir.glob(".staging-*"))
    combined = out + err
    assert "refused:" in out, combined
    assert "symbolic link" in out, combined
    assert "EXTRA.csv" not in combined
    assert "Traceback" not in combined


@pytest.mark.parametrize("target_kind", ["empty", "marker"])
def test_fetch_snapshot_late_target_never_replaces_existing_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target_kind: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    v1_before = _folder_state(snapshots_dir / "vintage-1")
    v2_before = _folder_state(snapshots_dir / "vintage-2")
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    target = snapshots_dir / "vintage-3"
    recorded: dict[str, object] = {}
    real_build_report = trada_fetch.acceptance.build_acceptance_report

    def build_and_create_late_target(*args: object, **kwargs: object) -> object:
        report = real_build_report(*args, **kwargs)
        target.mkdir()
        if target_kind == "marker":
            marker = target / "marker.txt"
            marker.write_text("late target\n", encoding="utf-8")
            marker.chmod(0o444)
        recorded["inode"] = target.lstat().st_ino
        recorded["state"] = _folder_state(target)
        return report

    monkeypatch.setattr(
        trada_fetch.acceptance,
        "build_acceptance_report",
        build_and_create_late_target,
    )

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert "inode" in recorded
    assert rc == 64, (target_kind, rc, out, err)
    assert target.is_dir()
    assert target.lstat().st_ino == recorded["inode"]
    assert _folder_state(target) == recorded["state"]
    assert _folder_state(snapshots_dir / "vintage-1") == v1_before
    assert _folder_state(snapshots_dir / "vintage-2") == v2_before
    assert ledger_path.read_bytes() == ledger_before
    assert not list(snapshots_dir.glob(".staging-*"))
    combined = out + err
    assert "refused:" in out, combined
    assert "docs/price-cache.md" in out, combined
    assert "3" not in combined
    assert "Traceback" not in combined


def test_fetch_snapshot_rename_unsupported_error_does_not_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    v1_before = _folder_state(snapshots_dir / "vintage-1")
    v2_before = _folder_state(snapshots_dir / "vintage-2")
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()

    def unsupported_rename(src: Path, dst: Path) -> None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS), str(src), None, str(dst))

    monkeypatch.setattr(trada_fetch, "_rename_noreplace", unsupported_rename)

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert rc == 1, (rc, out, err)
    assert not (snapshots_dir / "vintage-3").exists()
    assert not list(snapshots_dir.glob(".staging-*"))
    assert _folder_state(snapshots_dir / "vintage-1") == v1_before
    assert _folder_state(snapshots_dir / "vintage-2") == v2_before
    assert ledger_path.read_bytes() == ledger_before


@pytest.mark.parametrize("trigger", ["bad_receipt", "late_target_between_checks", "ledger_lock_symlink"])
def test_fetch_snapshot_refusal_under_lock_without_snapshots_dir_creates_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, trigger: str
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    assert not snapshots_dir.exists()

    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    real_eval = trada_fetch._evaluate_snapshot_decision
    calls = 0
    observed: dict[str, object] = {}

    def eval_with_concurrent_change(*args: object, **kwargs: object) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            probe_fd = os.open(env.research, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                try:
                    fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    observed["research_locked"] = True
                else:
                    fcntl.flock(probe_fd, fcntl.LOCK_UN)
                    observed["research_locked"] = False
            finally:
                os.close(probe_fd)
        result = real_eval(*args, **kwargs)
        if calls == 1:
            if trigger == "bad_receipt":
                ledger = Ledger(env.research, FixedClock(NOW))
                ledger.append(
                    "vintage_accepted",
                    {
                        "number": True,
                        "snapshot_digest": "sha256:bad",
                        "acceptance_report_digest": "sha256:bad",
                        "scope": "train-1",
                    },
                )
            elif trigger == "late_target_between_checks":
                target = snapshots_dir / "vintage-1"
                target.mkdir(parents=True)
                marker = target / "partial.txt"
                marker.write_text("between checks\n", encoding="utf-8")
                marker.chmod(0o444)
                observed["target_inode"] = target.lstat().st_ino
                observed["target_state"] = _folder_state(target)
                observed["ledger_before"] = ledger_path.read_bytes()
            elif trigger == "ledger_lock_symlink":
                lock_path = env.research / "ledger" / ".lock"
                if lock_path.exists() or lock_path.is_symlink():
                    lock_path.unlink()
                os.symlink("../snapshots/vintage-1/bars/EXTRA.csv", lock_path)
                observed["ledger_before"] = ledger_path.read_bytes()
            else:
                raise AssertionError(trigger)
            observed["paths_after_trigger"] = _all_relative_paths(env.research)
        return result

    monkeypatch.setattr(trada_fetch, "_evaluate_snapshot_decision", eval_with_concurrent_change)

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert calls == 2
    assert observed.get("research_locked") is True, observed
    assert rc == 64, (trigger, rc, out, err)
    assert "refused:" in out
    assert not (snapshots_dir / ".allocate.lock").exists()
    assert _all_relative_paths(env.research) == observed["paths_after_trigger"]
    if trigger in ("bad_receipt", "ledger_lock_symlink"):
        assert not snapshots_dir.exists()
    if trigger == "late_target_between_checks":
        target = snapshots_dir / "vintage-1"
        assert target.lstat().st_ino == observed["target_inode"]
        assert _folder_state(target) == observed["target_state"]
        assert ledger_path.read_bytes() == observed["ledger_before"]
    if trigger == "ledger_lock_symlink":
        assert ledger_path.read_bytes() == observed["ledger_before"]


def test_fetch_snapshot_normal_publication_verifies_without_allocate_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"

    rc1, out1, err1 = _run_fetch_snapshot_cli(env)
    assert rc1 == 0, (rc1, out1, err1)
    assert not (snapshots_dir / ".allocate.lock").exists()
    entry1 = (
        out1[out1.index("[[entry]]"):]
        .replace('"<owner>"', '"irbux"')
        .replace('"<YYYY-MM-DD>"', '"2026-12-17"')
        .replace('"<owner reason>"', '"first"')
    )
    vintages_path.write_text(
        f'schema = "trada/prereg-vintages/1"\nregistration = "{BT2}"\n\n{entry1}',
        encoding="utf-8",
    )
    _verify_committed_vintage(env, 1)
    v1_before = _folder_state(snapshots_dir / "vintage-1")

    _prepare_new_bars(env, monkeypatch, "0.50")
    rc2, out2, err2 = _run_fetch_snapshot_cli(env)
    assert rc2 == 0, (rc2, out2, err2)
    assert not (snapshots_dir / ".allocate.lock").exists()
    entry2 = (
        out2[out2.index("[[entry]]"):]
        .replace('"<owner>"', '"irbux"')
        .replace('"<YYYY-MM-DD>"', '"2026-12-17"')
        .replace('"<owner reason>"', '"second"')
    )
    vintages_path.write_text(
        vintages_path.read_text(encoding="utf-8") + "\n" + entry2,
        encoding="utf-8",
    )
    _verify_committed_vintage(env, 1)
    _verify_committed_vintage(env, 2)
    assert _folder_state(snapshots_dir / "vintage-1") == v1_before
    ledger = Ledger(env.research, FixedClock(NOW))
    assert ledger.verify() == (True, "")
    numbers = [r["data"]["number"] for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert numbers == [1, 2]


def _research_tree_state(root: Path) -> list[FolderEntry]:
    entries: list[FolderEntry] = []
    for current, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        current_path = Path(current)
        for name in (*dirnames, *filenames):
            path = current_path / name
            st = path.lstat()
            mode = stat.S_IMODE(st.st_mode)
            link_target = os.readlink(path) if stat.S_ISLNK(st.st_mode) else None
            digest = (
                hashlib.sha256(path.read_bytes()).hexdigest()
                if stat.S_ISREG(st.st_mode)
                else None
            )
            entries.append((path.relative_to(root).as_posix(), mode, st.st_ino, link_target, digest))
    entries.sort(key=lambda item: item[0])
    return entries


def _is_research_dir_locked(research: Path) -> bool:
    probe_fd = os.open(research, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(probe_fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(probe_fd)


@pytest.mark.parametrize("kind", ["ledger_dir", "ledger_file"])
def test_ledger_append_refuses_linked_ledger_dir_and_file(tmp_path: Path, kind: str) -> None:
    research = tmp_path / "research"
    research.mkdir()
    init_ledger(research, FixedClock(NOW), BT2, "sha256:00")

    ledger = Ledger(research, FixedClock(NOW))
    ledger_bytes = ledger.path.read_bytes()
    v2_dir = research / "snapshots" / "vintage-2"
    (v2_dir / "bars").mkdir(parents=True)

    if kind == "ledger_dir":
        target_dir = v2_dir / "ledger-target"
        target_dir.mkdir()
        target_ledger = target_dir / "run-ledger.jsonl"
        target_ledger.write_bytes(ledger_bytes)
        shutil.rmtree(ledger.dir)
        os.symlink(target_dir, ledger.dir)
        before_target = _folder_state(v2_dir)
    elif kind == "ledger_file":
        target_file = v2_dir / "bars" / "EXTRA.csv"
        ledger.path.unlink()
        os.symlink(target_file, ledger.path)
        before_target = _folder_state(v2_dir)
    else:
        raise AssertionError(kind)

    with pytest.raises(LedgerError) as exc_info:
        ledger.append("fetch", {"generation_id": "g1", "generation_digest": "sha256:11"})

    message = str(exc_info.value)
    assert "symbolic link" in message
    assert str(research) not in message
    assert "EXTRA.csv" not in message
    assert "ledger-target" not in message
    assert _folder_state(v2_dir) == before_target
    assert not (v2_dir / "ledger-target" / ".lock").exists()
    assert not (v2_dir / "bars" / "EXTRA.csv").exists()


@pytest.mark.parametrize("timing", ["pre_check", "between_checks"])
@pytest.mark.parametrize(
    "location",
    [
        "ledger_dir_to_vintage",
        "ledger_file",
        "ledger_lock",
        "snapshots_dir",
        "committed_vintage_file",
        "abandoned_snapshots",
        "other_research_folder",
    ],
)
def test_fetch_snapshot_refuses_symbolic_link_anywhere_in_research(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
    location: str,
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    ledger_dir = env.research / "ledger"
    ledger_path = ledger_dir / "run-ledger.jsonl"
    external_dir = tmp_path / "outside-dir"
    external_dir.mkdir()

    def apply_symlink() -> tuple[Path, Path, Path | None]:
        """Install one isolated symlink and return (backing_ledger, v2_dir, external_snapshots)."""
        v2 = snapshots_dir / "vintage-2"
        if location == "ledger_dir_to_vintage":
            target_dir = v2 / "ledger-target"
            target_dir.mkdir()
            backing_ledger = target_dir / "run-ledger.jsonl"
            shutil.copy2(ledger_path, backing_ledger)
            shutil.rmtree(ledger_dir)
            os.symlink("snapshots/vintage-2/ledger-target", ledger_dir)
            return backing_ledger, v2, None
        if location == "ledger_file":
            backing_ledger = tmp_path / "external-ledger.jsonl"
            shutil.move(str(ledger_path), str(backing_ledger))
            os.symlink(backing_ledger, ledger_path)
            return backing_ledger, v2, None
        if location == "ledger_lock":
            lock_path = ledger_dir / ".lock"
            if lock_path.exists() or lock_path.is_symlink():
                lock_path.unlink()
            os.symlink("../snapshots/vintage-2/bars/EXTRA.csv", lock_path)
            return ledger_path, v2, None
        if location == "snapshots_dir":
            external_snapshots = tmp_path / "external-snapshots"
            shutil.move(str(snapshots_dir), str(external_snapshots))
            os.symlink(external_snapshots, snapshots_dir)
            return ledger_path, external_snapshots / "vintage-2", external_snapshots
        if location == "committed_vintage_file":
            spy_path = v2 / "bars" / "SPY.csv"
            external_spy = tmp_path / "external-SPY.csv"
            external_spy.write_bytes(spy_path.read_bytes())
            external_spy.chmod(0o444)
            spy_path.unlink()
            os.symlink(external_spy, spy_path)
            return ledger_path, v2, None
        if location == "abandoned_snapshots":
            os.symlink("snapshots/vintage-2", env.research / "abandoned-snapshots")
            return ledger_path, v2, None
        if location == "other_research_folder":
            os.symlink(external_dir, env.research / "notes-link")
            return ledger_path, v2, None
        raise AssertionError(location)

    observed: dict[str, object] = {}
    removed_paths = _spy_remove_tree(monkeypatch)

    if timing == "pre_check":
        backing_ledger, v2_dir, external_snapshots = apply_symlink()
        _verify_committed_vintage(env, 2)
        observed["backing_ledger"] = backing_ledger
        observed["v2_dir"] = v2_dir
        observed["external_snapshots"] = external_snapshots
        observed["tree_before"] = _research_tree_state(env.research)
        observed["v2_before"] = _folder_state(v2_dir)
        observed["ledger_before"] = backing_ledger.read_bytes()
        if external_snapshots is not None:
            observed["external_snapshots_before"] = _folder_state(external_snapshots)
    else:
        real_eval = trada_fetch._evaluate_snapshot_decision
        calls = 0

        def eval_with_late_symlink(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            if calls == 2:
                observed["research_locked"] = _is_research_dir_locked(env.research)
            result = real_eval(*args, **kwargs)
            if calls == 1:
                backing_ledger, v2_dir, external_snapshots = apply_symlink()
                _verify_committed_vintage(env, 2)
                observed["backing_ledger"] = backing_ledger
                observed["v2_dir"] = v2_dir
                observed["external_snapshots"] = external_snapshots
                observed["tree_before"] = _research_tree_state(env.research)
                observed["v2_before"] = _folder_state(v2_dir)
                observed["ledger_before"] = backing_ledger.read_bytes()
                if external_snapshots is not None:
                    observed["external_snapshots_before"] = _folder_state(external_snapshots)
            return result

        monkeypatch.setattr(trada_fetch, "_evaluate_snapshot_decision", eval_with_late_symlink)

    rc, out, err = _run_fetch_snapshot_cli(env)

    if timing == "between_checks":
        assert observed.get("research_locked") is True, observed

    backing_ledger_path = observed["backing_ledger"]
    v2_dir_path = observed["v2_dir"]
    external_snapshots_path = observed["external_snapshots"]
    assert isinstance(backing_ledger_path, Path)
    assert isinstance(v2_dir_path, Path)

    assert rc == 64, (timing, location, rc, out, err)
    assert removed_paths == []
    assert _research_tree_state(env.research) == observed["tree_before"]
    assert _folder_state(v2_dir_path) == observed["v2_before"]
    assert backing_ledger_path.read_bytes() == observed["ledger_before"]
    if external_snapshots_path is not None:
        assert isinstance(external_snapshots_path, Path)
        assert _folder_state(external_snapshots_path) == observed["external_snapshots_before"]
    assert not (v2_dir_path / "ledger-target" / ".lock").exists()
    assert not (v2_dir_path / "bars" / "EXTRA.csv").exists()
    assert not (snapshots_dir / "vintage-3").exists()
    _verify_committed_vintage(env, 2)

    combined = out + err
    assert "refused:" in out, combined
    assert "symbolic link" in out, combined
    assert "Traceback" not in combined
    for forbidden in (
        "EXTRA.csv",
        "external-ledger",
        "external-snapshots",
        "external-SPY",
        "outside-dir",
        "notes-link",
        "abandoned-snapshots",
        "ledger-target",
        "vintage-2",
        "vintage-3",
    ):
        assert forbidden not in combined, (timing, location, forbidden, combined)


@pytest.mark.parametrize("timing", ["pre_check", "between_checks"])
@pytest.mark.parametrize(
    "error_mode",
    ["scandir_raises_oserror", "scandir_iter_raises_oserror"],
)
def test_fetch_snapshot_refuses_research_scan_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
    error_mode: str,
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    tree_before = _research_tree_state(env.research)
    ledger_before = ledger_path.read_bytes()
    removed_paths = _spy_remove_tree(monkeypatch)

    real_scandir = os.scandir
    research_scans = 0
    target_scan = 1 if timing == "pre_check" else 2

    class _FailingScanIterator:
        def __enter__(self) -> _FailingScanIterator:
            return self

        def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
            return None

        def __iter__(self) -> _FailingScanIterator:
            return self

        def __next__(self) -> os.DirEntry[str]:
            raise PermissionError(errno.EACCES, "Permission denied", "SECRET-SUBDIR")

    def failing_scandir(path: os.PathLike[str] | str | int = ".") -> object:
        nonlocal research_scans
        if isinstance(path, (str, os.PathLike)) and Path(path) == env.research:
            research_scans += 1
            if research_scans == target_scan:
                if error_mode == "scandir_raises_oserror":
                    raise PermissionError(errno.EACCES, "Permission denied", "SECRET-SUBDIR")
                return _FailingScanIterator()
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", failing_scandir)

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert research_scans == target_scan, (timing, error_mode, research_scans)
    assert rc == 64, (timing, error_mode, rc, out, err)
    assert removed_paths == []
    assert _research_tree_state(env.research) == tree_before
    assert ledger_path.read_bytes() == ledger_before
    assert not (snapshots_dir / "vintage-3").exists()
    _verify_committed_vintage(env, 2)

    combined = out + err
    assert "refused:" in out, combined
    assert "SECRET-SUBDIR" not in combined
    assert "Traceback" not in combined


@pytest.mark.skipif(os.geteuid() == 0, reason="root bypasses directory permission bits")
def test_fetch_snapshot_refuses_unreadable_research_subfolder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    restricted = env.research / "restricted-folder"
    restricted.mkdir()
    (restricted / "hidden.txt").write_text("secret\n", encoding="utf-8")
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()
    v2_before = _folder_state(env.research / "snapshots" / "vintage-2")
    removed_paths = _spy_remove_tree(monkeypatch)

    restricted.chmod(0o000)
    try:
        rc, out, err = _run_fetch_snapshot_cli(env)
    finally:
        restricted.chmod(0o700)

    assert rc == 64, (rc, out, err)
    assert removed_paths == []
    assert _folder_state(env.research / "snapshots" / "vintage-2") == v2_before
    assert ledger_path.read_bytes() == ledger_before
    assert not (env.research / "snapshots" / "vintage-3").exists()
    _verify_committed_vintage(env, 2)

    combined = out + err
    assert "refused:" in out, combined
    assert "restricted-folder" not in combined
    assert "Traceback" not in combined


@pytest.mark.parametrize("existing_kind", ["with_bars", "marker_only"])
def test_fetch_snapshot_staging_collision_preserves_existing_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing_kind: str
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    fixed_uuid = uuid.UUID(int=0)
    existing_staging = snapshots_dir / f".staging-{fixed_uuid.hex}"
    existing_staging.mkdir()
    if existing_kind == "with_bars":
        (existing_staging / "bars").mkdir()
    marker = existing_staging / "marker.txt"
    marker.write_text("foreign staging\n", encoding="utf-8")
    marker.chmod(0o444)

    existing_before = _folder_state(existing_staging)
    v1_before = _folder_state(snapshots_dir / "vintage-1")
    v2_before = _folder_state(snapshots_dir / "vintage-2")
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    ledger_before = ledger_path.read_bytes()
    removed_paths = _spy_remove_tree(monkeypatch)

    monkeypatch.setattr(uuid, "uuid4", lambda: fixed_uuid)

    rc, out, err = _run_fetch_snapshot_cli(env)

    assert rc == 1, (existing_kind, rc, out, err)
    assert removed_paths == []
    assert existing_staging.is_dir()
    assert _folder_state(existing_staging) == existing_before
    assert marker.read_text(encoding="utf-8") == "foreign staging\n"
    assert _folder_state(snapshots_dir / "vintage-1") == v1_before
    assert _folder_state(snapshots_dir / "vintage-2") == v2_before
    assert not (snapshots_dir / "vintage-3").exists()
    assert ledger_path.read_bytes() == ledger_before
    _verify_committed_vintage(env, 2)


def test_fetch_snapshot_normal_publication_with_old_regular_allocate_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    old_lock = snapshots_dir / ".allocate.lock"
    old_lock.write_bytes(b"legacy-allocate-lock\n")
    lock_inode = old_lock.lstat().st_ino
    lock_bytes = old_lock.read_bytes()
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"

    rc1, out1, err1 = _run_fetch_snapshot_cli(env)
    assert rc1 == 0, (rc1, out1, err1)
    assert old_lock.is_file() and not old_lock.is_symlink()
    assert old_lock.lstat().st_ino == lock_inode
    assert old_lock.read_bytes() == lock_bytes

    entry1 = (
        out1[out1.index("[[entry]]"):]
        .replace('"<owner>"', '"irbux"')
        .replace('"<YYYY-MM-DD>"', '"2026-12-17"')
        .replace('"<owner reason>"', '"first"')
    )
    vintages_path.write_text(
        f'schema = "trada/prereg-vintages/1"\nregistration = "{BT2}"\n\n{entry1}',
        encoding="utf-8",
    )
    _verify_committed_vintage(env, 1)
    v1_before = _folder_state(snapshots_dir / "vintage-1")

    _prepare_new_bars(env, monkeypatch, "0.50")
    rc2, out2, err2 = _run_fetch_snapshot_cli(env)
    assert rc2 == 0, (rc2, out2, err2)
    assert old_lock.is_file() and not old_lock.is_symlink()
    assert old_lock.lstat().st_ino == lock_inode
    assert old_lock.read_bytes() == lock_bytes

    entry2 = (
        out2[out2.index("[[entry]]"):]
        .replace('"<owner>"', '"irbux"')
        .replace('"<YYYY-MM-DD>"', '"2026-12-17"')
        .replace('"<owner reason>"', '"second"')
    )
    vintages_path.write_text(
        vintages_path.read_text(encoding="utf-8") + "\n" + entry2,
        encoding="utf-8",
    )
    _verify_committed_vintage(env, 1)
    _verify_committed_vintage(env, 2)
    assert _folder_state(snapshots_dir / "vintage-1") == v1_before
    ledger = Ledger(env.research, FixedClock(NOW))
    assert ledger.verify() == (True, "")
    numbers = [r["data"]["number"] for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert numbers == [1, 2]


def _open_fd_count() -> int:
    return len(os.listdir("/proc/self/fd"))


@pytest.mark.parametrize("timing", ["pre_check", "between_checks"])
@pytest.mark.parametrize("target_kind", ["ledger_file", "ledger_lock"])
def test_fetch_snapshot_refuses_hard_linked_ledger_and_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
    target_kind: str,
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    v2_dir = snapshots_dir / "vintage-2"
    ledger_dir = env.research / "ledger"
    ledger_path = ledger_dir / "run-ledger.jsonl"
    lock_path = ledger_dir / ".lock"
    assert lock_path.is_file() and not lock_path.is_symlink()

    def apply_hardlink() -> Path:
        if target_kind == "ledger_file":
            alias = v2_dir / "ledger-alias.jsonl"
            os.link(ledger_path, alias)
            return alias
        if target_kind == "ledger_lock":
            alias = v2_dir / "lock-alias.lock"
            os.link(lock_path, alias)
            return alias
        raise AssertionError(target_kind)

    observed: dict[str, object] = {}
    removed_paths = _spy_remove_tree(monkeypatch)

    if timing == "pre_check":
        alias_path = apply_hardlink()
        _verify_committed_vintage(env, 2)
        observed["alias_path"] = alias_path
        observed["tree_before"] = _research_tree_state(env.research)
        observed["v2_before"] = _folder_state(v2_dir)
        observed["ledger_before"] = ledger_path.read_bytes()
        observed["alias_before"] = alias_path.read_bytes()
    else:
        real_eval = trada_fetch._evaluate_snapshot_decision
        calls = 0

        def eval_with_late_hardlink(*args: object, **kwargs: object) -> object:
            nonlocal calls
            calls += 1
            if calls == 2:
                observed["research_locked"] = _is_research_dir_locked(env.research)
            result = real_eval(*args, **kwargs)
            if calls == 1:
                alias_path = apply_hardlink()
                _verify_committed_vintage(env, 2)
                observed["alias_path"] = alias_path
                observed["tree_before"] = _research_tree_state(env.research)
                observed["v2_before"] = _folder_state(v2_dir)
                observed["ledger_before"] = ledger_path.read_bytes()
                observed["alias_before"] = alias_path.read_bytes()
            return result

        monkeypatch.setattr(trada_fetch, "_evaluate_snapshot_decision", eval_with_late_hardlink)

    rc, out, err = _run_fetch_snapshot_cli(env)

    if timing == "between_checks":
        assert observed.get("research_locked") is True, observed

    alias_path_obj = observed["alias_path"]
    assert isinstance(alias_path_obj, Path)

    assert rc == 64, (timing, target_kind, rc, out, err)
    assert removed_paths == []
    assert _research_tree_state(env.research) == observed["tree_before"]
    assert _folder_state(v2_dir) == observed["v2_before"]
    assert ledger_path.read_bytes() == observed["ledger_before"]
    assert alias_path_obj.read_bytes() == observed["alias_before"]
    assert not (snapshots_dir / "vintage-3").exists()
    _verify_committed_vintage(env, 2)

    combined = out + err
    assert "refused:" in out, combined
    assert "hard link" in out, combined
    assert "Traceback" not in combined
    for forbidden in (
        str(env.research),
        "ledger-alias.jsonl",
        "lock-alias.lock",
        "run-ledger.jsonl",
        ".lock",
        "vintage-2",
        "vintage-3",
    ):
        assert forbidden not in combined, (timing, target_kind, forbidden, combined)


@pytest.mark.parametrize("target_kind", ["ledger_file", "ledger_lock"])
def test_ledger_append_refuses_hard_linked_ledger_and_lock(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target_kind: str,
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    v2_dir = env.research / "snapshots" / "vintage-2"
    ledger = Ledger(env.research, FixedClock(NOW))
    lock_path = ledger.dir / ".lock"
    assert lock_path.is_file() and not lock_path.is_symlink()

    if target_kind == "ledger_file":
        alias = v2_dir / "ledger-alias.jsonl"
        os.link(ledger.path, alias)
    elif target_kind == "ledger_lock":
        alias = v2_dir / "lock-alias.lock"
        os.link(lock_path, alias)
    else:
        raise AssertionError(target_kind)

    v2_before = _folder_state(v2_dir)
    ledger_before = ledger.path.read_bytes()
    alias_before = alias.read_bytes()
    fd_count_before = _open_fd_count()

    with pytest.raises(LedgerError) as exc_info:
        ledger.append("fetch", {"generation_id": "g-alias", "generation_digest": "sha256:11"})

    assert _open_fd_count() == fd_count_before
    message = str(exc_info.value)
    assert "hard link" in message
    for forbidden in (
        str(env.research),
        "ledger-alias.jsonl",
        "lock-alias.lock",
        "run-ledger.jsonl",
        ".lock",
        "vintage-2",
    ):
        assert forbidden not in message, (target_kind, forbidden, message)
    assert ledger.path.read_bytes() == ledger_before
    assert alias.read_bytes() == alias_before
    assert _folder_state(v2_dir) == v2_before
    _verify_committed_vintage(env, 2)


class _WrappedDirEntry:
    def __init__(
        self,
        inner: os.DirEntry[str],
        *,
        fail_is_dir: bool = False,
        fail_stat: bool = False,
        on_stat: Callable[[], None] | None = None,
    ) -> None:
        self._inner = inner
        self._fail_is_dir = fail_is_dir
        self._fail_stat = fail_stat
        self._on_stat = on_stat
        self.name = inner.name
        self.path = inner.path

    def inode(self) -> int:
        return self._inner.inode()

    def is_dir(self, *, follow_symlinks: bool = True) -> bool:
        if self._fail_is_dir:
            raise OSError(errno.EIO, "Input/output error", "SECRET-CLASSIFY")
        return self._inner.is_dir(follow_symlinks=follow_symlinks)

    def is_file(self, *, follow_symlinks: bool = True) -> bool:
        return self._inner.is_file(follow_symlinks=follow_symlinks)

    def is_symlink(self) -> bool:
        return self._inner.is_symlink()

    def stat(self, *, follow_symlinks: bool = True) -> os.stat_result:
        if self._on_stat is not None:
            self._on_stat()
        if self._fail_stat:
            raise OSError(errno.EIO, "Input/output error", "SECRET-STAT")
        return self._inner.stat(follow_symlinks=follow_symlinks)

    def __fspath__(self) -> str:
        return self._inner.__fspath__()


class _WrappedScandir:
    def __init__(
        self,
        inner: os.ScandirIterator[str],
        wrap: Callable[[os.DirEntry[str]], object],
    ) -> None:
        self._inner = inner
        self._wrap = wrap

    def __enter__(self) -> _WrappedScandir:
        self._inner.__enter__()
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        self._inner.__exit__(exc_type, exc, tb)

    def __iter__(self) -> _WrappedScandir:
        return self

    def __next__(self) -> object:
        return self._wrap(next(self._inner))

    def close(self) -> None:
        self._inner.close()


@pytest.mark.parametrize("timing", ["pre_check", "between_checks"])
def test_fetch_snapshot_refuses_scan_dir_classification_error_with_symlink(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    nested = env.research / "nested-folder"

    def install_nested_symlink() -> None:
        nested.mkdir()
        os.symlink("missing-target", nested / "dangling-link")

    observed: dict[str, object] = {}
    removed_paths = _spy_remove_tree(monkeypatch)
    real_scandir = os.scandir
    research_scans = 0
    inject_active = False

    def wrapped_scandir(path: os.PathLike[str] | str | int = ".") -> object:
        nonlocal research_scans
        inner = real_scandir(path)
        if inject_active and isinstance(path, (str, os.PathLike)) and Path(path) == env.research:
            research_scans += 1
            if timing == "pre_check" or research_scans >= 2:
                return _WrappedScandir(
                    inner,
                    lambda entry: (
                        _WrappedDirEntry(entry, fail_is_dir=True)
                        if entry.name == "nested-folder"
                        else entry
                    ),
                )
        return inner

    monkeypatch.setattr(os, "scandir", wrapped_scandir)

    if timing == "pre_check":
        install_nested_symlink()
        observed["tree_before"] = _research_tree_state(env.research)
        observed["ledger_before"] = ledger_path.read_bytes()
    else:
        real_eval = trada_fetch._evaluate_snapshot_decision
        calls = 0

        def eval_with_late_nested(*args: object, **kwargs: object) -> object:
            nonlocal calls, inject_active
            calls += 1
            if calls == 2:
                observed["research_locked"] = _is_research_dir_locked(env.research)
            result = real_eval(*args, **kwargs)
            if calls == 1:
                inject_active = False
                try:
                    install_nested_symlink()
                    observed["tree_before"] = _research_tree_state(env.research)
                    observed["ledger_before"] = ledger_path.read_bytes()
                finally:
                    inject_active = True
            return result

        monkeypatch.setattr(trada_fetch, "_evaluate_snapshot_decision", eval_with_late_nested)

    inject_active = True
    try:
        rc, out, err = _run_fetch_snapshot_cli(env)
    finally:
        inject_active = False

    if timing == "between_checks":
        assert observed.get("research_locked") is True, observed

    assert rc == 64, (timing, rc, out, err)
    assert removed_paths == []
    assert _research_tree_state(env.research) == observed["tree_before"]
    assert ledger_path.read_bytes() == observed["ledger_before"]
    assert not (snapshots_dir / "vintage-3").exists()
    _verify_committed_vintage(env, 2)

    combined = out + err
    assert "refused:" in out, combined
    assert "symbolic link" in out, combined
    assert "SECRET-CLASSIFY" not in combined
    assert "nested-folder" not in combined
    assert "dangling-link" not in combined
    assert "Traceback" not in combined


@pytest.mark.parametrize("timing", ["pre_check", "between_checks"])
@pytest.mark.parametrize("with_symlink", [True, False])
def test_fetch_snapshot_refuses_scan_entry_stat_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
    with_symlink: bool,
) -> None:
    env = _two_committed_vintages(tmp_path, monkeypatch)
    _verify_committed_vintage(env, 2)

    snapshots_dir = env.research / "snapshots"
    ledger_path = env.research / "ledger" / "run-ledger.jsonl"
    nested = env.research / "nested-folder"

    def install_nested() -> None:
        nested.mkdir()
        (nested / "note.txt").write_text("hello\n", encoding="utf-8")
        if with_symlink:
            os.symlink("missing-target", nested / "dangling-link")

    observed: dict[str, object] = {}
    removed_paths = _spy_remove_tree(monkeypatch)
    real_scandir = os.scandir
    research_scans = 0
    stat_calls = 0
    inject_active = False

    def record_stat() -> None:
        nonlocal stat_calls
        stat_calls += 1

    def wrapped_scandir(path: os.PathLike[str] | str | int = ".") -> object:
        nonlocal research_scans
        inner = real_scandir(path)
        if inject_active and isinstance(path, (str, os.PathLike)) and Path(path) == env.research:
            research_scans += 1
            if timing == "pre_check" or research_scans >= 2:
                return _WrappedScandir(
                    inner,
                    lambda entry: (
                        _WrappedDirEntry(entry, fail_stat=True, on_stat=record_stat)
                        if entry.name == "nested-folder"
                        else entry
                    ),
                )
        return inner

    monkeypatch.setattr(os, "scandir", wrapped_scandir)

    if timing == "pre_check":
        install_nested()
        observed["tree_before"] = _research_tree_state(env.research)
        observed["ledger_before"] = ledger_path.read_bytes()
    else:
        real_eval = trada_fetch._evaluate_snapshot_decision
        calls = 0

        def eval_with_late_nested(*args: object, **kwargs: object) -> object:
            nonlocal calls, inject_active
            calls += 1
            if calls == 2:
                observed["research_locked"] = _is_research_dir_locked(env.research)
            result = real_eval(*args, **kwargs)
            if calls == 1:
                inject_active = False
                try:
                    install_nested()
                    observed["tree_before"] = _research_tree_state(env.research)
                    observed["ledger_before"] = ledger_path.read_bytes()
                finally:
                    inject_active = True
            return result

        monkeypatch.setattr(trada_fetch, "_evaluate_snapshot_decision", eval_with_late_nested)

    inject_active = True
    try:
        rc, out, err = _run_fetch_snapshot_cli(env)
    finally:
        inject_active = False

    if timing == "between_checks":
        assert observed.get("research_locked") is True, observed

    assert stat_calls >= 1, (timing, with_symlink, stat_calls, rc, out, err)
    assert rc == 64, (timing, with_symlink, rc, out, err)
    assert removed_paths == []
    assert _research_tree_state(env.research) == observed["tree_before"]
    assert ledger_path.read_bytes() == observed["ledger_before"]
    assert not (snapshots_dir / "vintage-3").exists()
    _verify_committed_vintage(env, 2)

    combined = out + err
    assert "refused:" in out, combined
    assert "cannot scan" in out, combined
    assert "SECRET-STAT" not in combined
    assert "nested-folder" not in combined
    assert "Traceback" not in combined


def test_normal_publication_and_ledger_appends_keep_link_count_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    vintages_path = env.prereg_dir / f"{BT2}.vintages.toml"
    ledger = Ledger(env.research, FixedClock(NOW))
    lock_path = ledger.dir / ".lock"

    rc1, out1, err1 = _run_fetch_snapshot_cli(env)
    assert rc1 == 0, (rc1, out1, err1)
    assert os.lstat(ledger.path).st_nlink == 1
    assert os.lstat(lock_path).st_nlink == 1
    entry1 = (
        out1[out1.index("[[entry]]"):]
        .replace('"<owner>"', '"irbux"')
        .replace('"<YYYY-MM-DD>"', '"2026-12-17"')
        .replace('"<owner reason>"', '"first"')
    )
    vintages_path.write_text(
        f'schema = "trada/prereg-vintages/1"\nregistration = "{BT2}"\n\n{entry1}',
        encoding="utf-8",
    )
    _verify_committed_vintage(env, 1)

    _prepare_new_bars(env, monkeypatch, "0.50")
    assert os.lstat(ledger.path).st_nlink == 1
    assert os.lstat(lock_path).st_nlink == 1

    rc2, out2, err2 = _run_fetch_snapshot_cli(env)
    assert rc2 == 0, (rc2, out2, err2)
    assert os.lstat(ledger.path).st_nlink == 1
    assert os.lstat(lock_path).st_nlink == 1
    entry2 = (
        out2[out2.index("[[entry]]"):]
        .replace('"<owner>"', '"irbux"')
        .replace('"<YYYY-MM-DD>"', '"2026-12-17"')
        .replace('"<owner reason>"', '"second"')
    )
    vintages_path.write_text(
        vintages_path.read_text(encoding="utf-8") + "\n" + entry2,
        encoding="utf-8",
    )
    _verify_committed_vintage(env, 1)
    _verify_committed_vintage(env, 2)

    ledger.append("fetch", {"generation_id": "g-extra", "generation_digest": "sha256:aa"})
    started = ledger.append("run_started", {"identity": {"vintage": 2}})
    ledger.append("run_failed", {"sequence": started["seq"], "reason": "synthetic"})
    ledger.append("run_failed", {"refused": True, "reason": "synthetic refusal"})

    assert ledger.verify() == (True, "")
    assert os.lstat(ledger.path).st_nlink == 1
    assert os.lstat(lock_path).st_nlink == 1
    assert (snapshots_dir / "vintage-1").is_dir()
    assert (snapshots_dir / "vintage-2").is_dir()


@pytest.mark.parametrize("timing", ["pre_check", "under_lock"])
def test_fetch_snapshot_refuses_ledger_missing_final_newline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    timing: str,
) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    env = passing_env(tmp_path, monkeypatch)
    snapshots_dir = env.research / "snapshots"
    ledger = Ledger(env.research, FixedClock(NOW))
    ledger_path = ledger.path
    assert ledger.verify() == (True, "")
    assert not snapshots_dir.exists()

    def strip_final_newline() -> bytes:
        raw = ledger_path.read_bytes()
        assert raw.endswith(b"\n")
        unterminated = raw.removesuffix(b"\n")
        ledger_path.write_bytes(unterminated)
        assert ledger.verify() == (True, "")
        return unterminated

    research_st = env.research.lstat()
    research_id = (research_st.st_dev, research_st.st_ino)
    real_flock = fcntl.flock
    observed: dict[str, object] = {}
    fd_count_before = _open_fd_count()

    def is_research_fd(fd: object) -> bool:
        if isinstance(fd, int):
            fd_num = fd
        else:
            fileno = getattr(fd, "fileno", None)
            if not callable(fileno):
                return False
            fd_num = int(fileno())
        st = os.fstat(fd_num)
        return (st.st_dev, st.st_ino) == research_id

    if timing == "pre_check":
        observed["ledger_before"] = strip_final_newline()
        observed["tree_before"] = _research_tree_state(env.research)
        observed["waited_for_lock"] = False
        hold_fd = os.open(env.research, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            real_flock(hold_fd, fcntl.LOCK_EX)

            def flock_must_not_wait(fd: int, operation: int) -> None:
                if is_research_fd(fd) and (operation & fcntl.LOCK_EX):
                    try:
                        real_flock(fd, operation | fcntl.LOCK_NB)
                    except BlockingIOError:
                        observed["waited_for_lock"] = True
                        raise
                    return
                real_flock(fd, operation)

            monkeypatch.setattr(fcntl, "flock", flock_must_not_wait)
            rc, out, err = _run_fetch_snapshot_cli(env)
        finally:
            real_flock(hold_fd, fcntl.LOCK_UN)
            os.close(hold_fd)
    else:
        def flock_with_late_strip(fd: int, operation: int) -> None:
            if (
                is_research_fd(fd)
                and (operation & fcntl.LOCK_EX)
                and "ledger_before" not in observed
            ):
                observed["ledger_before"] = strip_final_newline()
                observed["tree_before"] = _research_tree_state(env.research)
                real_flock(fd, operation)
                observed["research_locked"] = _is_research_dir_locked(env.research)
                return
            real_flock(fd, operation)

        monkeypatch.setattr(fcntl, "flock", flock_with_late_strip)
        rc, out, err = _run_fetch_snapshot_cli(env)

    assert _open_fd_count() == fd_count_before
    if timing == "pre_check":
        assert observed["waited_for_lock"] is False, observed
    else:
        assert observed.get("research_locked") is True, observed

    assert rc == 64, (timing, rc, out, err)
    assert not snapshots_dir.exists()
    assert ledger_path.read_bytes() == observed["ledger_before"]
    assert _research_tree_state(env.research) == observed["tree_before"]
    assert not any(r["type"] == "vintage_accepted" for r in ledger.records())

    combined = out + err
    assert "refused:" in out, combined
    assert "newline" in out, combined
    assert "Traceback" not in combined
    head = ledger.head()
    assert head is not None
    for forbidden in (
        str(env.research),
        "run-ledger.jsonl",
        "vintage-1",
        str(head["hash"]),
    ):
        assert forbidden not in combined, (timing, forbidden, combined)
