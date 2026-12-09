"""The append-only run ledger with a hash chain (design A.11).

One file in the research folder: ``ledger/run-ledger.jsonl``. No command takes
another ledger path. It uses the chain code of the journal. The first record
(``genesis``) names the registration; its hash is the ledger identity.
``run_started`` is synced to disk before the engine computes; ``run_completed``
before the command prints.
"""

from __future__ import annotations

import fcntl
import json
import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from trada.canonical import canonical_dumps, hash_canonical, to_jsonable
from trada.clock import Clock, format_ts, parse_ts
from trada.journal import GENESIS_HASH, record_hash

LEDGER_VERSION = 1
LEDGER_NAME = "run-ledger.jsonl"
RECORD_TYPES = frozenset({
    "genesis", "fetch", "acceptance_report", "vintage_accepted", "build_authorized",
    "run_started", "run_completed", "run_failed", "sealed_detail", "runner_frozen",
    "vintage_promoted", "paper_identity_pinned", "snapshot_deleted",
})
ENVELOPE_FIELDS = frozenset({"v", "seq", "ts", "type", "data", "prev_hash", "hash"})


class LedgerError(Exception):
    """The ledger cannot be appended to or read."""


class Ledger:
    def __init__(self, research_dir: str | Path, clock: Clock) -> None:
        self.dir = Path(research_dir) / "ledger"
        self.path = self.dir / LEDGER_NAME
        self.clock = clock

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self.dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.dir / ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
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
        if record_type not in RECORD_TYPES:
            raise LedgerError(f"unknown ledger record type {record_type!r}")
        payload = to_jsonable(dict(data))
        with self._lock():
            records = self.records()
            if records:
                last = records[-1]
                seq, prev_hash, last_ts = last["seq"] + 1, last["hash"], last["ts"]
            else:
                seq, prev_hash, last_ts = 1, GENESIS_HASH, None
            now = self.clock.now()
            if last_ts is not None and now < parse_ts(last_ts):
                now = parse_ts(last_ts)
            record = {"v": LEDGER_VERSION, "seq": seq, "ts": format_ts(now),
                      "type": record_type, "data": payload, "prev_hash": prev_hash}
            record["hash"] = record_hash(record)
            line = (canonical_dumps(record) + "\n").encode("utf-8")
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                view = memoryview(line)
                while view:
                    view = view[os.write(fd, view):]
                os.fsync(fd)
            finally:
                os.close(fd)
        return record

    def verify(self) -> tuple[bool, str]:
        records = self.records()
        prev_hash = GENESIS_HASH
        prev_seq = 0
        for record in records:
            if set(record) != ENVELOPE_FIELDS:
                return False, f"seq {record.get('seq')}: wrong envelope"
            if record["hash"] != record_hash(record):
                return False, f"seq {record['seq']}: hash mismatch"
            if record["prev_hash"] != prev_hash:
                return False, f"seq {record['seq']}: broken chain"
            if record["seq"] != prev_seq + 1:
                return False, f"seq {record['seq']}: wrong sequence"
            prev_hash, prev_seq = record["hash"], record["seq"]
        return True, ""


def init_ledger(research_dir: str | Path, clock: Clock, registration: str,
                registration_sha256: str) -> dict[str, Any]:
    """Start the run ledger one time (the owner). The genesis hash is the identity."""
    ledger = Ledger(research_dir, clock)
    if ledger.records():
        raise LedgerError("the ledger already exists")
    return ledger.append("genesis", {"registration": registration,
                                     "registration_sha256": registration_sha256})