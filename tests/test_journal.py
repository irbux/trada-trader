"""Journal append, verify and tamper detection."""

from __future__ import annotations

import fcntl
import json
import os
import pathlib
import threading
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

import trada.journal as journal_module
from trada.canonical import canonical_dumps, CanonicalError
from trada.cli import main
from trada.clock import FixedClock
from trada.journal import GENESIS_HASH, HEAD_TMP_NAME, Journal, JournalError, read_records, verify
from trada.killswitch import is_engaged

from tests.support.builders import BASIC_INPUTS, FIXTURE_CONFIG


DAY1 = datetime(2026, 12, 6, 23, 0, tzinfo=timezone.utc)


DAY2 = datetime(2026, 12, 7, 14, 40, tzinfo=timezone.utc)


@pytest.fixture
def jdir(tmp_path):
    return tmp_path / "state" / "journal"


def build(jdir, per_day=3):
    jdir.parent.mkdir(parents=True, exist_ok=True)
    clock = FixedClock(DAY1)
    journal = Journal(jdir, clock)
    for i in range(per_day):
        journal.append("operator_action", {"action": "note", "n": i, "amount": Decimal("1.50")})
        clock.advance(1)
    clock.set(DAY2)
    for i in range(per_day):
        journal.append("alert", {"kind": "test", "message": f"m{i}"}, session_id="2026-12-07-paper-01")
        clock.advance(1)
    return journal


def files(jdir):
    return sorted(p for p in jdir.iterdir() if p.name.endswith(".jsonl"))


def lines(path):
    return path.read_bytes().split(b"\n")[:-1]


def write_lines(path, items):
    path.write_bytes(b"".join(item + b"\n" for item in items))


def test_empty_journal_passes(jdir):
    assert verify(jdir).ok
    jdir.mkdir(parents=True)
    result = verify(jdir)
    assert result.ok and result.records == 0


def test_clean_journal_over_two_day_files_passes(jdir):
    build(jdir)
    assert [p.name for p in files(jdir)] == ["2026-12-06.jsonl", "2026-12-07.jsonl"]
    result = verify(jdir)
    assert result.ok, result.failure
    assert result.records == 6 and result.last_seq == 6
    assert result.warnings == []


def test_record_envelope_and_chain(jdir):
    build(jdir)
    records = read_records(jdir)
    assert records[0]["prev_hash"] == GENESIS_HASH
    assert [r["seq"] for r in records] == [1, 2, 3, 4, 5, 6]
    for earlier, later in zip(records, records[1:]):
        assert later["prev_hash"] == earlier["hash"]
    assert records[0]["data"]["amount"] == "1.50"
    assert records[0]["ts"] == "2026-12-06T23:00:00.000000Z"
    head = json.loads((jdir / "HEAD").read_text())
    assert head == {"seq": 6, "hash": records[-1]["hash"]}


def test_each_line_is_canonical_json(jdir):
    build(jdir)
    for path in files(jdir):
        for line in lines(path):
            assert canonical_dumps(json.loads(line)).encode() == line


def _fails(jdir, check=None):
    result = verify(jdir)
    assert not result.ok
    if check is not None:
        assert result.failure.check == check, result.failure
    return result


def test_changed_field_fails(jdir):
    build(jdir)
    path = files(jdir)[0]
    items = lines(path)
    record = json.loads(items[1])
    record["data"]["n"] = 99
    items[1] = canonical_dumps(record).encode()
    write_lines(path, items)
    result = _fails(jdir, "hash")
    assert result.failure.file == path.name and result.failure.line == 2 and result.failure.seq == 2


def test_removed_middle_line_fails(jdir):
    build(jdir)
    path = files(jdir)[0]
    items = lines(path)
    write_lines(path, [items[0], items[2]])
    _fails(jdir, "prev_hash")


def test_removed_last_line_fails(jdir):
    build(jdir)
    path = files(jdir)[-1]
    write_lines(path, lines(path)[:-1])
    _fails(jdir, "head")


def test_rollback_with_rewritten_head_is_caught_only_when_inconsistent(jdir):
    """A coordinated rollback of records and HEAD.

    Known limitation (design note, risk 1): a hash chain is not a signature.
    A person who removes the newest records and rewrites HEAD to the new
    newest record makes a consistent-looking journal, and verify passes. Verify
    still catches a rollback where HEAD and the records do not agree.
    """
    build(jdir)
    records = read_records(jdir)
    path = files(jdir)[-1]
    items = lines(path)

    # Inconsistent rollback: 2 records removed, HEAD rewritten to the first removed one.
    write_lines(path, items[:-2])
    (jdir / "HEAD").write_text(canonical_dumps({"seq": 5, "hash": records[4]["hash"]}))
    _fails(jdir, "head")

    # Inconsistent rollback: HEAD names the right seq with a wrong hash.
    (jdir / "HEAD").write_text(canonical_dumps({"seq": 4, "hash": records[3]["prev_hash"]}))
    _fails(jdir, "head")

    # Consistent rollback: HEAD matches the new newest record. Verify cannot detect it.
    (jdir / "HEAD").write_text(canonical_dumps({"seq": 4, "hash": records[3]["hash"]}))
    result = verify(jdir)
    assert result.ok and result.last_seq == 4


def test_removed_first_day_file_fails(jdir):
    build(jdir)
    files(jdir)[0].unlink()
    _fails(jdir, "prev_hash")


def test_removed_newest_day_file_fails(jdir):
    build(jdir)
    files(jdir)[-1].unlink()
    _fails(jdir, "head")


def test_inserted_line_fails(jdir):
    build(jdir)
    path = files(jdir)[0]
    items = lines(path)
    write_lines(path, [items[0], items[1], items[1], items[2]])
    _fails(jdir, "prev_hash")


def test_swapped_lines_fail(jdir):
    build(jdir)
    path = files(jdir)[0]
    items = lines(path)
    write_lines(path, [items[0], items[2], items[1]])
    _fails(jdir, "prev_hash")


def test_added_white_space_fails(jdir):
    build(jdir)
    path = files(jdir)[0]
    items = lines(path)
    items[1] = items[1].replace(b'","', b'", "', 1)
    write_lines(path, items)
    _fails(jdir, "canonical")


def test_cut_last_line_fails(jdir):
    build(jdir)
    path = files(jdir)[-1]
    raw = path.read_bytes()
    path.write_bytes(raw[:-20])
    _fails(jdir, "truncated_line")


def test_extra_file_fails(jdir):
    build(jdir)
    (jdir / "notes.txt").write_text("hello")
    _fails(jdir, "unexpected_file")


def test_record_in_the_wrong_day_file_fails(jdir):
    build(jdir)
    first, second = files(jdir)
    moved = lines(second)[0]
    write_lines(first, lines(first) + [moved])
    write_lines(second, lines(second)[1:])
    _fails(jdir, "ts_date")


def test_missing_head_fails(jdir):
    build(jdir)
    (jdir / "HEAD").unlink()
    _fails(jdir, "head")


def test_head_behind_by_one_passes_with_a_warning_and_next_append_repairs(jdir):
    journal = build(jdir)
    records = read_records(jdir)
    (jdir / "HEAD").write_text(canonical_dumps({"seq": 5, "hash": records[4]["hash"]}))
    result = verify(jdir)
    assert result.ok
    assert "head_behind" in result.warnings
    journal.append("alert", {"kind": "x", "message": "y"})
    result = verify(jdir)
    assert result.ok and result.warnings == [] and result.last_seq == 7


def test_head_behind_by_two_fails(jdir):
    build(jdir)
    records = read_records(jdir)
    (jdir / "HEAD").write_text(canonical_dumps({"seq": 4, "hash": records[3]["hash"]}))
    _fails(jdir, "head")


def test_append_refuses_when_head_does_not_match(jdir):
    journal = build(jdir)
    (jdir / "HEAD").write_text(canonical_dumps({"seq": 2, "hash": "sha256:" + "1" * 64}))
    with pytest.raises(JournalError):
        journal.append("alert", {"kind": "x", "message": "y"})


def test_unknown_type_is_a_warning(jdir):
    jdir.parent.mkdir(parents=True)
    journal = Journal(jdir, FixedClock(DAY2))
    journal.append("something_new", {"a": 1})
    result = verify(jdir)
    assert result.ok
    assert result.warnings == ["unknown_type:something_new@seq1"]


def test_float_is_refused(jdir):
    jdir.parent.mkdir(parents=True)
    journal = Journal(jdir, FixedClock(DAY2))
    with pytest.raises(CanonicalError):
        journal.append("alert", {"value": 1.5})
    assert not jdir.exists() or not files(jdir)


@pytest.mark.parametrize("name", ["key", "secret", "token", "password", "account_id"])
def test_secret_like_key_is_refused(jdir, name):
    jdir.parent.mkdir(parents=True)
    journal = Journal(jdir, FixedClock(DAY2))
    with pytest.raises(ValueError):
        journal.append("alert", {"nested": {name: "x"}})


def test_ts_never_goes_back(jdir):
    jdir.parent.mkdir(parents=True)
    clock = FixedClock(DAY2)
    journal = Journal(jdir, clock)
    first = journal.append("alert", {"kind": "a", "message": "b"})
    clock.set(DAY2 - timedelta(hours=1))
    second = journal.append("alert", {"kind": "a", "message": "b"})
    assert second["ts"] == first["ts"]
    assert verify(jdir).ok


def test_journal_has_no_update_or_delete():
    names = {n for n in dir(Journal) if not n.startswith("_")}
    assert names == {"append", "records", "get"}


def test_append_fsyncs_the_record_and_head(jdir, fsync_counter):
    jdir.parent.mkdir(parents=True)
    Journal(jdir, FixedClock(DAY2)).append("alert", {"kind": "a", "message": "b"})
    assert fsync_counter.calls == 2


@pytest.fixture
def unreadable_day_files(monkeypatch):
    """Make every journal day file raise PermissionError on read (no permission bits used)."""
    real = pathlib.Path.read_bytes

    def read_bytes(self):
        if self.name.endswith(".jsonl"):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    def enable():
        monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes)
    return enable


def _cli(state_dir, *argv):
    return main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir), *argv])


def test_verify_reports_an_unreadable_day_file_as_a_failure(state_dir, unreadable_day_files):
    assert _cli(state_dir, "run", "--dry-run", "--inputs", str(BASIC_INPUTS)) == 0
    unreadable_day_files()
    result = verify(state_dir / "journal")
    assert result.ok is False
    assert result.failure.check == "unreadable"


def test_kill_with_an_unreadable_journal_still_creates_kill(state_dir, unreadable_day_files):
    assert _cli(state_dir, "run", "--dry-run", "--inputs", str(BASIC_INPUTS)) == 0
    unreadable_day_files()
    assert main(["--state-dir", str(state_dir), "kill", "--reason", "journal broken"]) == 0
    assert is_engaged(state_dir / "KILL")


def test_run_with_an_unreadable_journal_engages_kill_and_exits_5(state_dir, unreadable_day_files):
    assert _cli(state_dir, "run", "--dry-run", "--inputs", str(BASIC_INPUTS)) == 0
    unreadable_day_files()
    assert _cli(state_dir, "run", "--mode", "paper", "--inputs", str(BASIC_INPUTS)) == 5
    assert json.loads((state_dir / "KILL").read_text())["trigger"] == "journal_invalid"
    assert not (state_dir / "sim-broker.json").exists()


def test_verify_waits_for_a_concurrent_append(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    journal.append("alert", {"kind": "a", "message": "2"})
    day = jdir / "2026-12-07.jsonl"
    head = jdir / "HEAD"
    before_day, before_head = day.read_bytes(), head.read_bytes()
    journal.append("alert", {"kind": "a", "message": "3"})
    after_day, after_head = day.read_bytes(), head.read_bytes()
    day.write_bytes(before_day)
    head.write_bytes(before_head)
    new_line = after_day[len(before_day):]

    # Act as a writer in the middle of the third append, holding the append lock.
    fd = os.open(jdir / ".lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    results = []
    try:
        with open(day, "ab") as handle:
            handle.write(new_line[:20])
        assert not journal_module._verify_snapshot(jdir).ok  # an unlocked read sees the partial state
        thread = threading.Thread(target=lambda: results.append(verify(jdir)))
        thread.start()
        thread.join(0.3)
        assert thread.is_alive() and results == []  # verify waits for the lock
        with open(day, "ab") as handle:
            handle.write(new_line[20:])
        head.write_bytes(after_head)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    thread.join(5)
    assert results and results[0].ok and results[0].warnings == [] and results[0].last_seq == 3


def test_leftover_head_tmp_after_an_interrupted_replace_passes(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    (jdir / "HEAD.tmp").write_text('{"hash":"sha256:x","seq":9')
    result = verify(jdir)
    assert result.ok, result.failure
    journal.append("alert", {"kind": "a", "message": "2"})
    assert verify(jdir).ok


def test_verify_creates_no_file(tmp_path):
    jdir = tmp_path / "journal"
    jdir.mkdir()
    verify(jdir)
    assert list(jdir.iterdir()) == []


def test_two_first_appends_to_an_empty_folder(tmp_path):
    jdir = tmp_path / "journal"
    barrier = threading.Barrier(2)
    errors = []

    def append(n):
        try:
            barrier.wait()
            Journal(jdir, FixedClock(NOW)).append("alert", {"kind": "a", "message": str(n)})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=append, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert errors == []
    result = verify(jdir)
    assert result.ok and result.records == 2


def test_verify_retries_under_the_lock_when_a_first_append_appears(tmp_path, monkeypatch):
    # The bytes of the first record, built in another folder with the same clock.
    ref = tmp_path / "ref"
    Journal(ref, FixedClock(NOW)).append("alert", {"kind": "a", "message": "1"})
    line = (ref / "2026-12-07.jsonl").read_bytes()
    head = (ref / "HEAD").read_bytes()
    jdir = tmp_path / "journal"
    jdir.mkdir()
    real = journal_module._verify_snapshot
    seen = []

    def racing(directory):
        if not seen:
            # A first append starts while verify reads without a lock file.
            fd = os.open(jdir / ".lock", os.O_RDWR | os.O_CREAT)
            fcntl.flock(fd, fcntl.LOCK_EX)
            with open(jdir / "2026-12-07.jsonl", "ab") as handle:
                handle.write(line[:20])

            def finish():
                time.sleep(0.2)
                with open(jdir / "2026-12-07.jsonl", "ab") as handle:
                    handle.write(line[20:])
                (jdir / "HEAD").write_bytes(head)
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            threading.Thread(target=finish, daemon=True).start()
        result = real(directory)
        seen.append(result)
        return result

    monkeypatch.setattr(journal_module, "_verify_snapshot", racing)
    result = verify(jdir)
    assert not seen[0].ok  # the unlocked read saw the partial first append
    assert len(seen) == 2
    assert result.ok and result.records == 1


def _one_record_journal(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    return jdir, journal


def test_head_tmp_folder_fails_verify_and_blocks_append(tmp_path):
    jdir, journal = _one_record_journal(tmp_path)
    (jdir / "HEAD.tmp").mkdir()
    result = verify(jdir)
    assert not result.ok and result.failure.check == "unexpected_file"
    day, head = jdir / "2026-12-07.jsonl", jdir / "HEAD"
    day_before, head_before = day.read_bytes(), head.read_bytes()
    with pytest.raises(JournalError):
        journal.append("alert", {"kind": "a", "message": "2"})
    # Round 3, item 3: a refused append changes nothing.
    assert day.read_bytes() == day_before
    assert head.read_bytes() == head_before
    (jdir / "HEAD.tmp").rmdir()
    result = verify(jdir)
    assert result.ok and result.warnings == [] and result.last_seq == 1


def test_head_tmp_symlink_fails_verify_and_is_never_written_through(tmp_path):
    jdir, journal = _one_record_journal(tmp_path)
    target = tmp_path / "target.txt"
    target.write_text("keep me")
    os.symlink(target, jdir / "HEAD.tmp")
    result = verify(jdir)
    assert not result.ok and result.failure.check == "unexpected_file"
    day_before = (jdir / "2026-12-07.jsonl").read_bytes()
    head_before = (jdir / "HEAD").read_bytes()
    with pytest.raises(JournalError):
        journal.append("alert", {"kind": "a", "message": "2"})
    assert target.read_text() == "keep me"
    assert (jdir / "2026-12-07.jsonl").read_bytes() == day_before
    assert (jdir / "HEAD").read_bytes() == head_before


def test_head_symlink_fails_verify(tmp_path):
    jdir, _ = _one_record_journal(tmp_path)
    real_head = tmp_path / "head-copy"
    real_head.write_bytes((jdir / "HEAD").read_bytes())
    (jdir / "HEAD").unlink()
    os.symlink(real_head, jdir / "HEAD")
    assert not verify(jdir).ok


def test_ordinary_leftover_head_tmp_is_recovered(tmp_path):
    jdir, journal = _one_record_journal(tmp_path)
    (jdir / "HEAD.tmp").write_text("partial")
    assert verify(jdir).ok
    journal.append("alert", {"kind": "a", "message": "2"})
    assert not (jdir / "HEAD.tmp").exists()
    result = verify(jdir)
    assert result.ok and result.last_seq == 2


NOW = datetime(2026, 12, 7, 14, 40, tzinfo=timezone.utc)


def _journal(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    return jdir, journal


def _snapshot(jdir):
    return {p.name: p.read_bytes() for p in sorted(jdir.iterdir()) if p.name != ".lock"}


def _assert_refused_and_unchanged(jdir, journal, before, exc_type):
    with pytest.raises(exc_type):
        journal.append("alert", {"kind": "a", "message": "2"})
    assert _snapshot(jdir) == before  # day file and HEAD byte-identical, no HEAD.tmp
    assert not os.path.lexists(jdir / HEAD_TMP_NAME)


def test_head_tmp_create_failure_leaves_journal_unchanged(tmp_path, monkeypatch):
    jdir, journal = _journal(tmp_path)
    before = _snapshot(jdir)
    real_open = os.open

    def failing_open(path, flags, *args, **kwargs):
        if os.path.basename(os.fspath(path)) == HEAD_TMP_NAME:
            raise PermissionError("injected: cannot create HEAD.tmp")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", failing_open)
    _assert_refused_and_unchanged(jdir, journal, before, PermissionError)
    monkeypatch.setattr(os, "open", real_open)
    journal.append("alert", {"kind": "a", "message": "2"})
    result = verify(jdir)
    assert result.ok and result.warnings == [] and result.last_seq == 2


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory permissions")
def test_read_only_journal_folder_leaves_journal_unchanged(tmp_path):
    jdir, journal = _journal(tmp_path)
    before = _snapshot(jdir)
    os.chmod(jdir, 0o555)
    try:
        _assert_refused_and_unchanged(jdir, journal, before, PermissionError)
    finally:
        os.chmod(jdir, 0o755)
    result = verify(jdir)
    assert result.ok and result.warnings == [] and result.last_seq == 1


def test_failed_day_file_write_removes_head_tmp(tmp_path, monkeypatch):
    jdir, journal = _journal(tmp_path)
    before = _snapshot(jdir)
    real_write = os.write

    def failing_write(fd, data):
        raise OSError("injected: day file write failed")

    monkeypatch.setattr(os, "write", failing_write)
    _assert_refused_and_unchanged(jdir, journal, before, OSError)
    monkeypatch.setattr(os, "write", real_write)
    journal.append("alert", {"kind": "a", "message": "2"})
    assert verify(jdir).ok
