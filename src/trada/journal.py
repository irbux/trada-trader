"""Append-only, hash-chained JSONL journal.

The journal has no update and no delete function.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import stat
from collections.abc import Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterator

from trada.canonical import CanonicalError, canonical_dumps, hash_canonical, to_jsonable
from trada.clock import Clock, format_ts, parse_ts

ENVELOPE_VERSION = 1
GENESIS_HASH = "sha256:" + "0" * 64
ENVELOPE_FIELDS = frozenset({"v", "seq", "ts", "type", "session_id", "data", "prev_hash", "hash"})
FORBIDDEN_KEYS = frozenset({"key", "secret", "token", "password", "account_id"})
DAY_FILE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.jsonl$")
HEAD_NAME = "HEAD"
HEAD_TMP_NAME = "HEAD.tmp"
LOCK_NAME = ".lock"
_HASH_RE = re.compile(r"^sha256:[0-9a-f]{64}$")

RECORD_TYPES = frozenset({
    "session_start", "preflight", "certificate_check", "inputs", "base_weights", "overlay",
    "account_snapshot", "plan", "limit_breach", "dry_run_result", "submission_start", "order",
    "fill", "reconciliation", "halt", "kill_switch", "operator_action", "alert", "session_end",
})


class JournalError(Exception):
    """The journal cannot be appended to or read."""


def _check_keys(value: Any, path: str = "data") -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            if isinstance(key, str) and key.lower() in FORBIDDEN_KEYS:
                raise ValueError(f"journal refuses the key {key!r} at {path}")
            _check_keys(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_keys(item, f"{path}[{index}]")


def record_hash(record: Mapping[str, Any]) -> str:
    """Hash of the canonical JSON of the record without the ``hash`` field."""
    body = {k: v for k, v in record.items() if k != "hash"}
    return hash_canonical(body)


def _day_files(journal_dir: Path) -> list[Path]:
    if not journal_dir.is_dir():
        return []
    return sorted(p for p in journal_dir.iterdir() if DAY_FILE_RE.fullmatch(p.name))


class Journal:
    """Writes records to ``STATE_DIR/journal``. It has its own clock."""

    def __init__(self, journal_dir: str | Path, clock: Clock) -> None:
        self.dir = Path(journal_dir)
        self.clock = clock

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self.dir.mkdir(exist_ok=True)
        fd = os.open(self.dir / LOCK_NAME, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)

    def _read_head(self) -> dict[str, Any] | None:
        path = self.dir / HEAD_NAME
        if not path.exists():
            return None
        try:
            head = json.loads(path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            raise JournalError(f"HEAD is not readable: {exc}") from exc
        if not isinstance(head, dict) or set(head) != {"seq", "hash"}:
            raise JournalError("HEAD has a wrong format")
        return head

    def _read_last(self) -> dict[str, Any] | None:
        files = _day_files(self.dir)
        if not files:
            return None
        raw = files[-1].read_bytes()
        if not raw.endswith(b"\n"):
            raise JournalError(f"{files[-1].name}: the last line is not complete")
        last_line = raw[:-1].rsplit(b"\n", 1)[-1]
        try:
            record = json.loads(last_line.decode("utf-8"))
        except ValueError as exc:
            raise JournalError(f"{files[-1].name}: the last line is not JSON") from exc
        if not isinstance(record, dict) or not ENVELOPE_FIELDS <= set(record):
            raise JournalError(f"{files[-1].name}: the last line is not a record")
        return record

    def append(self, record_type: str, data: Mapping[str, Any], *,
               session_id: str | None = None) -> dict[str, Any]:
        """Append one record and return it as written."""
        if not isinstance(record_type, str) or not record_type:
            raise ValueError("record type must be a non-empty string")
        _check_keys(data)
        payload = to_jsonable(dict(data))
        with self._lock():
            head = self._read_head()
            last = self._read_last()
            if head is None and last is None:
                seq, prev_hash, last_ts = 1, GENESIS_HASH, None
            elif head is None or last is None:
                raise JournalError("HEAD and the day files do not agree")
            elif last["seq"] == head["seq"] and last["hash"] == head["hash"]:
                seq, prev_hash, last_ts = last["seq"] + 1, last["hash"], last["ts"]
            elif last["seq"] == head["seq"] + 1 and last["prev_hash"] == head["hash"]:
                # An interrupted append: the record is there, HEAD is behind.
                seq, prev_hash, last_ts = last["seq"] + 1, last["hash"], last["ts"]
            else:
                raise JournalError("the newest record does not match HEAD")

            now = self.clock.now()
            if last_ts is not None:
                newest = parse_ts(last_ts)
                if now < newest:
                    now = newest
            record: dict[str, Any] = {
                "v": ENVELOPE_VERSION,
                "seq": seq,
                "ts": format_ts(now),
                "type": record_type,
                "session_id": session_id,
                "data": payload,
                "prev_hash": prev_hash,
            }
            record["hash"] = record_hash(record)
            line = (canonical_dumps(record) + "\n").encode("utf-8")
            # Create the temporary HEAD before anything is written to the day
            # file: a refused append must leave the day file and HEAD unchanged.
            head_fd = self._open_head_tmp()
            try:
                day_path = self.dir / f"{record['ts'][:10]}.jsonl"
                fd = os.open(day_path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
                try:
                    view = memoryview(line)
                    while view:
                        written = os.write(fd, view)
                        view = view[written:]
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except BaseException:
                os.close(head_fd)
                try:
                    os.unlink(self.dir / HEAD_TMP_NAME)
                except OSError:
                    pass
                raise
            self._write_head(head_fd, seq, record["hash"])
        return record

    def _prepare_head_tmp(self) -> None:
        """Refuse a HEAD.tmp that is not a regular file; remove an ordinary leftover."""
        tmp = self.dir / HEAD_TMP_NAME
        try:
            info = os.lstat(tmp)
        except FileNotFoundError:
            info = None
        if info is not None:
            if not stat.S_ISREG(info.st_mode):
                raise JournalError("HEAD.tmp is not a regular file; the journal needs a manual check")
            os.unlink(tmp)  # left over from an interrupted HEAD replacement

    def _open_head_tmp(self) -> int:
        """Prepare and create HEAD.tmp; return the open file descriptor."""
        self._prepare_head_tmp()
        # Exclusive create, no symbolic link followed: never write through a planted path.
        return os.open(self.dir / HEAD_TMP_NAME,
                       os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)

    def _write_head(self, fd: int, seq: int, digest: str) -> None:
        """Write HEAD into the open HEAD.tmp, then rename it. Call this only
        after the day file is synced."""
        data = memoryview(canonical_dumps({"seq": seq, "hash": digest}).encode("utf-8"))
        try:
            while data:
                data = data[os.write(fd, data):]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(self.dir / HEAD_TMP_NAME, self.dir / HEAD_NAME)

    def records(self) -> list[dict[str, Any]]:
        return read_records(self.dir)

    def get(self, seq: int) -> dict[str, Any] | None:
        for record in self.records():
            if record.get("seq") == seq:
                return record
        return None


def read_records(journal_dir: str | Path) -> list[dict[str, Any]]:
    """Read every record. This does not verify the chain; call ``verify`` for that."""
    out: list[dict[str, Any]] = []
    for path in _day_files(Path(journal_dir)):
        for line in path.read_bytes().splitlines():
            if line.strip():
                out.append(json.loads(line.decode("utf-8")))
    return out


@dataclass
class VerifyFailure:
    file: str | None
    line: int | None
    seq: int | None
    check: str
    detail: str

    def to_data(self) -> dict[str, Any]:
        return {"file": self.file, "line": self.line, "seq": self.seq,
                "check": self.check, "detail": self.detail}


@dataclass
class VerifyResult:
    ok: bool
    records: int = 0
    last_seq: int | None = None
    last_hash: str | None = None
    warnings: list[str] = field(default_factory=list)
    failure: VerifyFailure | None = None

    def to_data(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "records": self.records,
            "last_seq": self.last_seq,
            "last_hash": self.last_hash,
            "warnings": list(self.warnings),
            "failure": self.failure.to_data() if self.failure else None,
        }


@contextmanager
def _shared_lock(directory: Path) -> Iterator[bool]:
    """Hold the append lock shared while verify reads. Create no file.

    An append holds the lock exclusive, so verify sees the journal before or
    after an append, never in the middle of one. Yield ``False`` when there is
    no lock file yet: then the caller must check again after its read.
    """
    try:
        fd = os.open(directory / LOCK_NAME, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield False
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield True
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def verify(journal_dir: str | Path) -> VerifyResult:
    """Read-only verification of the whole journal (design note 6.4).

    It never raises for a journal problem: an unreadable file or folder is a
    verification failure (``ok`` false), so the caller can engage the kill switch.
    """
    directory = Path(journal_dir)
    try:
        if not directory.exists():
            return VerifyResult(ok=True)
        for _ in range(3):
            with _shared_lock(directory) as locked:
                result = _verify_snapshot(directory)
            if locked or not os.path.lexists(directory / LOCK_NAME):
                return result
            # A first append created the lock while verify read without it:
            # read again, under the lock.
        return result
    except Exception as exc:  # an I/O error must not escape as a crash
        return VerifyResult(ok=False, failure=VerifyFailure(
            None, None, None, "unreadable", f"{type(exc).__name__}: {exc}"))


def _verify_snapshot(directory: Path) -> VerifyResult:
    result = VerifyResult(ok=True)

    def fail(file: str | None, line: int | None, seq: Any, check: str, detail: str) -> VerifyResult:
        result.ok = False
        result.failure = VerifyFailure(file, line, seq if isinstance(seq, int) else None, check, detail)
        return result

    if not directory.exists():
        return result
    if not directory.is_dir():
        return fail(None, None, None, "journal_dir", "the journal path is not a folder")

    day_files: list[Path] = []
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.name in (HEAD_NAME, HEAD_TMP_NAME):
            # HEAD and HEAD.tmp must be regular files. HEAD.tmp is a leftover of an
            # interrupted HEAD replacement; the next append removes it.
            if not stat.S_ISREG(os.lstat(entry).st_mode):
                return fail(entry.name, None, None, "unexpected_file",
                            f"{entry.name} is not a regular file")
            continue
        if entry.name == LOCK_NAME:
            continue
        if DAY_FILE_RE.fullmatch(entry.name) and entry.is_file() and not entry.is_symlink():
            day_files.append(entry)
            continue
        return fail(entry.name, None, None, "unexpected_file", f"unexpected entry {entry.name!r}")

    prev_hash = GENESIS_HASH
    prev_seq = 0
    prev_ts = None
    last: dict[str, Any] | None = None
    for path in day_files:
        name = path.name
        file_date = DAY_FILE_RE.fullmatch(name).group(1)  # type: ignore[union-attr]
        try:
            raw = path.read_bytes()
        except OSError as exc:
            return fail(name, None, None, "unreadable", f"cannot read: {exc.strerror or exc}")
        if not raw:
            return fail(name, None, None, "empty_file", "the day file is empty")
        lines = raw.split(b"\n")
        if lines[-1] != b"":
            return fail(name, len(lines), None, "truncated_line", "the last line has no line end")
        lines = lines[:-1]
        for number, line in enumerate(lines, start=1):
            try:
                record = json.loads(line.decode("utf-8"))
            except ValueError as exc:
                return fail(name, number, None, "parse", f"not JSON: {exc}")
            if not isinstance(record, dict) or set(record) != ENVELOPE_FIELDS:
                return fail(name, number, None, "envelope", "the envelope fields are wrong")
            seq = record["seq"]
            if (record["v"] != ENVELOPE_VERSION or isinstance(seq, bool) or not isinstance(seq, int)
                    or not isinstance(record["ts"], str) or not isinstance(record["type"], str)
                    or not (record["session_id"] is None or isinstance(record["session_id"], str))
                    or not isinstance(record["data"], dict)
                    or not isinstance(record["prev_hash"], str)
                    or not isinstance(record["hash"], str)
                    or not _HASH_RE.fullmatch(record["hash"])):
                return fail(name, number, seq, "envelope", "an envelope field has a wrong type")
            try:
                canonical = canonical_dumps(record).encode("utf-8")
            except CanonicalError as exc:
                return fail(name, number, seq, "canonical", str(exc))
            if canonical != line:
                return fail(name, number, seq, "canonical", "the line is not canonical JSON")
            if record_hash(record) != record["hash"]:
                return fail(name, number, seq, "hash", "the record hash does not match")
            if record["prev_hash"] != prev_hash:
                return fail(name, number, seq, "prev_hash", "the chain is broken")
            if seq != prev_seq + 1:
                return fail(name, number, seq, "seq", f"expected seq {prev_seq + 1}")
            try:
                ts = parse_ts(record["ts"])
                if format_ts(ts) != record["ts"]:
                    raise ValueError("not in the journal format")
            except ValueError as exc:
                return fail(name, number, seq, "ts", f"bad timestamp: {exc}")
            if prev_ts is not None and ts < prev_ts:
                return fail(name, number, seq, "ts_order", "the timestamp goes back")
            if record["ts"][:10] != file_date:
                return fail(name, number, seq, "ts_date", "the timestamp date is not the file date")
            if record["type"] not in RECORD_TYPES:
                result.warnings.append(f"unknown_type:{record['type']}@seq{seq}")
            prev_hash, prev_seq, prev_ts, last = record["hash"], seq, ts, record
            result.records += 1

    head_path = directory / HEAD_NAME
    head: Any = None
    if head_path.exists():
        try:
            head = json.loads(head_path.read_text("utf-8"))
        except (OSError, ValueError) as exc:
            return fail(HEAD_NAME, None, None, "head", f"HEAD is not readable: {exc}")
        if not isinstance(head, dict) or set(head) != {"seq", "hash"}:
            return fail(HEAD_NAME, None, None, "head", "HEAD has a wrong format")
    if last is None:
        if head is not None:
            return fail(HEAD_NAME, None, None, "head", "HEAD exists but the journal has no record")
        return result
    if head is None:
        return fail(HEAD_NAME, None, last["seq"], "head", "HEAD is missing")
    if head["seq"] == last["seq"] and head["hash"] == last["hash"]:
        pass
    elif head["seq"] == last["seq"] - 1 and head["hash"] == last["prev_hash"]:
        result.warnings.append("head_behind")
    else:
        return fail(HEAD_NAME, None, last["seq"], "head", "the newest record does not match HEAD")
    result.last_seq = last["seq"]
    result.last_hash = last["hash"]
    return result
