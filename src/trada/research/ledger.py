"""The append-only run ledger with a hash chain (design A.11).

One file in the research folder: ``ledger/run-ledger.jsonl``. No command takes
another ledger path. It uses the chain code of the journal. The first record
(``genesis``) names the registration; its hash is the ledger identity.
``run_started`` is synced to disk before the engine computes; ``run_completed``
before the command prints.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from trada.canonical import canonical_dumps, hash_canonical, to_jsonable
from trada.clock import Clock, format_ts, parse_ts
from trada.journal import GENESIS_HASH, record_hash

LEDGER_VERSION = 1
LEDGER_NAME = "run-ledger.jsonl"
RECORD_TYPES = frozenset({
    "genesis", "fetch", "vintage_accepted",
    "run_started", "run_completed", "run_failed",
})
ENVELOPE_FIELDS = frozenset({"v", "seq", "ts", "type", "data", "prev_hash", "hash"})


class LedgerError(Exception):
    """The ledger cannot be appended to or read."""


def verify_records(records: Sequence[object]) -> tuple[bool, str]:
    if not records:
        return False, "the ledger is empty (no genesis record)"
    first = records[0]
    if not isinstance(first, Mapping) or first.get("type") != "genesis":
        return False, "the first ledger record is not genesis"
    prev_hash = GENESIS_HASH
    prev_seq = 0
    for record in records:
        if not isinstance(record, Mapping) or set(record) != ENVELOPE_FIELDS:
            raw_seq = record.get("seq") if isinstance(record, Mapping) else None
            seq_label = raw_seq if isinstance(raw_seq, int) and not isinstance(raw_seq, bool) else None
            return False, f"seq {seq_label}: wrong envelope"
        seq = record["seq"]
        rec_hash = record["hash"]
        rec_prev = record["prev_hash"]
        if not isinstance(seq, int) or isinstance(seq, bool):
            return False, "wrong sequence"
        if not isinstance(rec_hash, str) or rec_hash != record_hash(record):
            return False, f"seq {seq}: hash mismatch"
        if not isinstance(rec_prev, str) or rec_prev != prev_hash:
            return False, f"seq {seq}: broken chain"
        if seq != prev_seq + 1:
            return False, f"seq {seq}: wrong sequence"
        prev_hash, prev_seq = rec_hash, seq
    return True, ""


class Ledger:
    def __init__(self, research_dir: str | Path, clock: Clock) -> None:
        self.dir = Path(research_dir) / "ledger"
        self.path = self.dir / LEDGER_NAME
        self.clock = clock

    def _open_ledger_dir_fd(self) -> int:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            return os.open(self.dir, flags)
        except FileNotFoundError:
            self.dir.parent.mkdir(parents=True, exist_ok=True)
            try:
                os.mkdir(self.dir)
            except FileExistsError:
                pass
            try:
                return os.open(self.dir, flags)
            except OSError as exc:
                if exc.errno in (errno.ELOOP, errno.ENOTDIR) and self.dir.is_symlink():
                    raise LedgerError("the ledger directory must not be a symbolic link") from exc
                raise
        except OSError as exc:
            if exc.errno in (errno.ELOOP, errno.ENOTDIR) and self.dir.is_symlink():
                raise LedgerError("the ledger directory must not be a symbolic link") from exc
            raise

    @contextmanager
    def _lock(self) -> Iterator[None]:
        dir_fd = self._open_ledger_dir_fd()
        try:
            try:
                fd = os.open(
                    ".lock",
                    os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW,
                    0o644,
                    dir_fd=dir_fd,
                )
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LedgerError("the ledger lock path must not be a symbolic link") from exc
                raise
        finally:
            os.close(dir_fd)
        locked = False
        try:
            if os.fstat(fd).st_nlink > 1:
                raise LedgerError("the ledger lock file must not have hard links")
            fcntl.flock(fd, fcntl.LOCK_EX)
            locked = True
            yield
        finally:
            if locked:
                fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_bytes().splitlines():
            if line.strip():
                out.append(json.loads(line.decode("utf-8")))
        return out

    def head(self) -> dict[str, Any] | None:
        records = self.records()
        return records[-1] if records else None

    def identity(self) -> str | None:
        records = self.records()
        return records[0]["hash"] if records else None

    def append(self, record_type: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self._lock():
            return self._append_locked(record_type, data)

    def _build_record(
        self,
        record_type: str,
        payload: object,
        records: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, Any], bytes]:
        if records:
            last = records[-1]
            seq, prev_hash, last_ts = last["seq"] + 1, last["hash"], last["ts"]
        else:
            seq, prev_hash, last_ts = 1, GENESIS_HASH, None
        now = self.clock.now()
        if last_ts is not None and now < parse_ts(last_ts):
            now = parse_ts(last_ts)
        record: dict[str, Any] = {
            "v": LEDGER_VERSION,
            "seq": seq,
            "ts": format_ts(now),
            "type": record_type,
            "data": payload,
            "prev_hash": prev_hash,
        }
        record["hash"] = record_hash(record)
        line = (canonical_dumps(record) + "\n").encode("utf-8")
        return record, line

    @staticmethod
    def _write_line(fd: int, line: bytes) -> None:
        view = memoryview(line)
        while view:
            view = view[os.write(fd, view):]
        os.fsync(fd)

    def _append_locked(self, record_type: str, data: Mapping[str, Any]) -> dict[str, Any]:
        if record_type not in RECORD_TYPES:
            raise LedgerError(f"unknown ledger record type {record_type!r}")
        payload = to_jsonable(dict(data))
        dir_fd = self._open_ledger_dir_fd()
        fd: int | None = None
        try:
            try:
                fd = os.open(
                    LEDGER_NAME,
                    os.O_RDWR | os.O_APPEND | os.O_NOFOLLOW,
                    dir_fd=dir_fd,
                )
            except FileNotFoundError:
                record, line = self._build_record(record_type, payload, ())
                try:
                    fd = os.open(
                        LEDGER_NAME,
                        os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                        0o644,
                        dir_fd=dir_fd,
                    )
                except FileExistsError as exc:
                    raise LedgerError("the ledger file appeared during creation") from exc
                except OSError as exc:
                    if exc.errno == errno.ELOOP:
                        raise LedgerError("the ledger file must not be a symbolic link") from exc
                    raise
                self._write_line(fd, line)
                return record
            except OSError as exc:
                if exc.errno == errno.ELOOP:
                    raise LedgerError("the ledger file must not be a symbolic link") from exc
                raise

            st = os.fstat(fd)
            if st.st_nlink > 1:
                raise LedgerError("the ledger file must not have hard links")
            if st.st_size > 0:
                os.lseek(fd, -1, os.SEEK_END)
                if os.read(fd, 1) != b"\n":
                    raise LedgerError("the ledger file does not end with a newline")
            record, line = self._build_record(record_type, payload, self.records())
            self._write_line(fd, line)
            return record
        finally:
            try:
                if fd is not None:
                    os.close(fd)
            finally:
                os.close(dir_fd)

    def verify(self) -> tuple[bool, str]:
        return verify_records(self.records())

    def verify_reports(self, reports_dir: str | Path) -> tuple[bool, str]:
        """Compare the reports on disk with the run_completed records (R17, T56).

        Every run_completed needs a report whose digest matches; a report with no
        run_completed record is an orphan and fails the check."""
        reports = Path(reports_dir)
        completed: dict[int, str] = {}
        failed: set[int] = set()
        started: set[int] = set()
        for record in self.records():
            if record["type"] == "run_started":
                started.add(record["seq"])
            elif record["type"] == "run_completed":
                seq = record["data"].get("sequence")
                digest = record["data"].get("report_digest")
                if seq is None or digest is None:
                    return False, f"seq {record['seq']}: run_completed lacks sequence or digest"
                seq = int(seq)
                # Each completion must reference its actual start (finding 17).
                if seq not in started:
                    return False, f"run {seq} completed but has no run_started record"
                if seq in failed:
                    return False, f"run {seq} has both a failed and a completed record"
                if seq in completed:
                    return False, f"run {seq} has more than one run_completed record"
                completed[seq] = digest
            elif record["type"] == "run_failed":
                seq = record["data"].get("sequence")
                if seq is None:
                    # A refused real-run request is recorded as failed without a start
                    # and without a score (item 14). It is a terminal record of its own.
                    if record["data"].get("refused"):
                        continue
                    return False, f"seq {record['seq']}: run_failed lacks sequence"
                seq = int(seq)
                if seq not in started:
                    return False, f"run {seq} failed but has no run_started record"
                if seq in completed:
                    return False, f"run {seq} has both a completed and a failed record"
                if seq in failed:
                    return False, f"run {seq} has more than one run_failed record"
                failed.add(seq)
        # A start with no completion or failure receipt is an unfinished attempt, not a
        # success: verification distinguishes completed, failed and unfinished (SME 11).
        unfinished = started - set(completed) - failed
        if unfinished:
            return False, f"run {min(unfinished)} is unfinished (no completion or failure receipt)"
        for seq, digest in completed.items():
            path = reports / str(seq) / "report.json"
            if not path.is_file():
                return False, f"run {seq} completed but its report is missing"
            actual = hash_canonical(json.loads(path.read_text("utf-8")))
            if actual != digest:
                return False, f"run {seq}: the report digest differs from the ledger"
        if reports.is_dir():
            for child in reports.iterdir():
                if child.is_dir() and child.name.isdigit() and int(child.name) not in completed:
                    if (child / "report.json").is_file():
                        return False, f"orphan report {child.name} has no run_completed record"
        return True, ""


def init_ledger(research_dir: str | Path, clock: Clock, registration: str,
                registration_sha256: str) -> dict[str, Any]:
    """Start the run ledger one time (the owner), under one lock (R17)."""
    ledger = Ledger(research_dir, clock)
    with ledger._lock():
        if ledger.records():
            raise LedgerError("the ledger already exists")
        return ledger._append_locked("genesis", {"registration": registration,
                                                 "registration_sha256": registration_sha256})