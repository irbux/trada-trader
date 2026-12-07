"""Journal append, verify and tamper detection."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from trada.canonical import CanonicalError, canonical_dumps
from trada.clock import FixedClock
from trada.journal import GENESIS_HASH, Journal, JournalError, read_records, verify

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
