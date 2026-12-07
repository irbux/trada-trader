"""State directory: paths, the session lock and values derived from the journal."""

from __future__ import annotations

import fcntl
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Iterator


class StateDirError(Exception):
    """The state directory is missing or locked."""


class StateDirMissing(StateDirError):
    pass


class StateLocked(StateDirError):
    pass


class StateDir:
    """A state directory. It must exist: the code never creates it."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        if not self.path.is_dir():
            raise StateDirMissing(f"state directory does not exist: {self.path}")

    @property
    def journal_dir(self) -> Path:
        return self.path / "journal"

    @property
    def kill_path(self) -> Path:
        return self.path / "KILL"

    @property
    def lock_path(self) -> Path:
        return self.path / "session.lock"

    @property
    def sim_broker_path(self) -> Path:
        return self.path / "sim-broker.json"

    def relative(self, name: str) -> Path:
        return self.path / name

    @contextmanager
    def session_lock(self) -> Iterator[None]:
        """Take ``session.lock`` without waiting. Raise ``StateLocked`` if it is held."""
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise StateLocked(f"another process holds {self.lock_path.name}") from exc
        try:
            yield
        finally:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


GOOD_OUTCOMES = ("CLEAN", "NO_CHANGE")


@dataclass
class SessionSummary:
    session_id: str
    session_date: str | None
    mode: str | None
    started_seq: int
    ended: bool = False
    outcome: str | None = None
    exploratory: bool | None = None
    orders_planned: int | None = None
    submission_started: bool = False
    recovered: bool = False
    reconciled: bool = False
    client_order_ids: list[str] = field(default_factory=list)

    @property
    def display_outcome(self) -> str:
        return self.outcome if self.ended and self.outcome else "INCOMPLETE"

    def to_data(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "mode": self.mode,
            "outcome": self.display_outcome,
            "exploratory": self.exploratory,
            "orders": self.orders_planned,
        }


def summarize_sessions(records: Iterable[dict[str, Any]]) -> dict[str, SessionSummary]:
    """Build one summary per session id, in journal order."""
    sessions: dict[str, SessionSummary] = {}
    recovered: set[str] = set()
    for record in records:
        rtype = record.get("type")
        data = record.get("data") or {}
        sid = record.get("session_id")
        if rtype == "halt" and data.get("recovered_session_id"):
            recovered.add(data["recovered_session_id"])
        if sid is None:
            continue
        if rtype == "session_start":
            sessions[sid] = SessionSummary(
                session_id=sid,
                session_date=data.get("session_date"),
                mode=data.get("mode"),
                started_seq=record.get("seq", 0),
            )
            continue
        summary = sessions.get(sid)
        if summary is None:
            continue
        if rtype == "plan":
            ids = data.get("client_order_ids") or {}
            summary.client_order_ids = [ids[k] for k in sorted(ids)]
            summary.orders_planned = len(ids)
        elif rtype == "submission_start":
            summary.submission_started = True
        elif rtype == "reconciliation":
            summary.reconciled = True
        elif rtype == "session_end":
            summary.ended = True
            summary.outcome = data.get("outcome")
            summary.exploratory = data.get("exploratory")
            if data.get("orders_planned") is not None:
                summary.orders_planned = data.get("orders_planned")
    for sid in recovered:
        if sid in sessions:
            sessions[sid].recovered = True
    return sessions


def peak_equity(records: Iterable[dict[str, Any]]) -> Decimal | None:
    """Highest equity in all ``account_snapshot`` records."""
    peak: Decimal | None = None
    for record in records:
        if record.get("type") != "account_snapshot":
            continue
        try:
            equity = Decimal(str((record.get("data") or {}).get("equity")))
        except (InvalidOperation, ValueError):
            continue
        if not equity.is_finite():
            continue
        if peak is None or equity > peak:
            peak = equity
    return peak


def clean_streak(records: list[dict[str, Any]]) -> int:
    """Newest paper sessions in a row that are CLEAN or NO_CHANGE and not exploratory.

    A HALTED session, an incomplete paper session or any ``kill_switch`` event
    ends the streak. ``ALREADY_DONE`` neither counts nor ends it.
    """
    sessions = summarize_sessions(records)
    ended: set[str] = set()
    count = 0
    for record in reversed(records):
        rtype = record.get("type")
        if rtype == "kill_switch":
            break
        sid = record.get("session_id")
        if rtype == "session_end" and sid in sessions:
            summary = sessions[sid]
            ended.add(sid)
            if summary.mode != "paper":
                continue
            if summary.outcome == "ALREADY_DONE":
                continue
            if summary.outcome in GOOD_OUTCOMES and summary.exploratory is False:
                count += 1
                continue
            break
        if rtype == "session_start" and sid in sessions and sid not in ended:
            if sessions[sid].mode == "paper":
                break
    return count
