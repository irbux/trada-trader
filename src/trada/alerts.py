"""Alerts. trada-0003 writes them to standard error and to the journal."""

from __future__ import annotations

import sys
from typing import TYPE_CHECKING, Protocol, TextIO

from trada.canonical import canonical_dumps

if TYPE_CHECKING:
    from trada.journal import Journal


class AlertSink(Protocol):
    def send(self, kind: str, message: str, *, session_id: str | None = None,
             journal: bool = True) -> None: ...


class LogAlertSink:
    """Writes one line ``TRADA-ALERT {json}`` to standard error and journals ``alert``."""

    def __init__(self, journal: "Journal | None" = None, stream: TextIO | None = None) -> None:
        self.journal = journal
        self.stream = stream

    def send(self, kind: str, message: str, *, session_id: str | None = None,
             journal: bool = True) -> None:
        line = "TRADA-ALERT " + canonical_dumps(
            {"kind": kind, "message": message, "session_id": session_id})
        stream = self.stream or sys.stderr
        print(line, file=stream, flush=True)
        if journal and self.journal is not None:
            try:
                self.journal.append("alert", {"kind": kind, "message": message},
                                    session_id=session_id)
            except Exception as exc:  # an alert must never stop the caller
                print(f"warning: alert not journaled: {exc}", file=stream, flush=True)
