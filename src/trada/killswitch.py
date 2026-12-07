"""Kill switch file ``STATE_DIR/KILL``.

The kill switch is engaged while the path exists in any form: an empty file, a
damaged file, a folder or a broken symbolic link. No code reads the content to
make a decision. The content is for people.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from trada.canonical import canonical_dumps
from trada.clock import Clock, format_ts

if TYPE_CHECKING:
    from trada.alerts import AlertSink
    from trada.journal import Journal

KILL_SCHEMA = "trada/kill/1"
SOURCES = ("operator", "auto")
TRIGGERS = (
    "manual", "daily_loss_limit", "max_drawdown", "reconciliation_mismatch", "broker_errors",
    "interrupted_session", "journal_invalid", "internal_error",
)


class KillSwitchError(Exception):
    """The kill switch file could not be created."""


def is_engaged(path: str | Path) -> bool:
    """True unless ``lstat`` confirms that the path is missing.

    Any other outcome means engaged: a file of any type, a folder, a symbolic
    link (also a broken one), a FIFO, and any error during the lookup.
    """
    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    except Exception:
        return True
    return True


MAX_CONTENT_BYTES = 64 * 1024


def read_content(path: str | Path) -> Any:
    """Content of the file for display. Never used for a decision.

    It reads only a confirmed regular file, opened without following a symbolic
    link and without blocking, so a link to another file or a FIFO is never read.
    """
    p = Path(path)
    try:
        info = os.lstat(p)
    except OSError as exc:
        return {"note": f"KILL cannot be inspected: {exc.strerror or exc}"}
    if stat.S_ISLNK(info.st_mode):
        return {"note": "KILL is a symbolic link; its target is not read"}
    if stat.S_ISDIR(info.st_mode):
        return {"note": "KILL is a folder"}
    if not stat.S_ISREG(info.st_mode):
        return {"note": "KILL is not a regular file; it is not read"}
    try:
        fd = os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError as exc:
        return {"note": f"KILL is not readable: {exc.strerror or exc}"}
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):  # replaced between lstat and open
            return {"note": "KILL is not a regular file; it is not read"}
        raw = os.read(fd, MAX_CONTENT_BYTES)
    except OSError as exc:
        return {"note": f"KILL is not readable: {exc.strerror or exc}"}
    finally:
        os.close(fd)
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text


def engage(path: str | Path, *, clock: Clock, source: str, trigger: str, reason: str,
           operator: str | None = None, session_id: str | None = None,
           journal: "Journal | None" = None, alerts: "AlertSink | None" = None,
           journal_alert: bool = True) -> str:
    """Engage the kill switch. Return ``engaged`` or ``already_engaged``.

    Order: 1. create the file, 2. journal, 3. alert. A journal failure cannot
    stop the engage, because the file comes first.
    """
    if source not in SOURCES:
        raise ValueError(f"unknown kill switch source: {source}")
    if trigger not in TRIGGERS:
        raise ValueError(f"unknown kill switch trigger: {trigger}")
    content = {
        "schema": KILL_SCHEMA,
        "engaged_at": format_ts(clock.now()),
        "source": source,
        "trigger": trigger,
        "reason": reason,
        "operator": operator,
        "session_id": session_id,
    }
    event = "engaged"
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        event = "already_engaged"
    except OSError as exc:
        if is_engaged(path):
            event = "already_engaged"
        else:
            raise KillSwitchError(f"cannot create the kill switch file: {exc}") from exc
    else:
        try:
            os.write(fd, (canonical_dumps(content) + "\n").encode("utf-8"))
            os.fsync(fd)
        except OSError:
            pass  # an empty file stays, and it still means engaged
        finally:
            os.close(fd)

    data = {"event": event, "trigger": trigger, "source": source, "reason": reason,
            "operator": operator}
    if journal is not None:
        try:
            journal.append("kill_switch", data, session_id=session_id)
        except Exception as exc:
            print(f"warning: kill switch event not journaled: {exc}", file=sys.stderr)
    if alerts is not None:
        try:
            alerts.send("kill_switch", f"kill switch {event}: {trigger}: {reason}",
                        session_id=session_id, journal=journal_alert and journal is not None)
        except Exception as exc:
            print(f"warning: alert failed: {exc}", file=sys.stderr)
    return event


@dataclass(frozen=True)
class ReleaseResult:
    status: str  # "released", "not_engaged", "journal_invalid", "release_failed"
    detail: str = ""


def release(path: str | Path, *, journal: "Journal", operator: str, reason: str,
            verify_ok: bool, verify_detail: str = "") -> ReleaseResult:
    """Release the kill switch. The caller holds the session lock and verified the journal."""
    if not operator or not operator.strip() or not reason or not reason.strip():
        raise ValueError("release needs a non-empty operator and reason")
    p = Path(path)
    if not is_engaged(p):
        return ReleaseResult("not_engaged", "the kill switch is not engaged")
    if not verify_ok:
        return ReleaseResult("journal_invalid", verify_detail or "the journal does not verify")
    content = read_content(p)
    # Keep the old content as text: a person can write anything into the file.
    old_content = content if isinstance(content, str) else json.dumps(content, sort_keys=True)
    journal.append("operator_action", {"action": "release", "operator": operator, "reason": reason})
    journal.append("kill_switch", {
        "event": "released", "trigger": "manual", "source": "operator", "reason": reason,
        "operator": operator, "old_content": old_content,
    })
    try:
        if stat.S_ISDIR(os.lstat(p).st_mode):
            os.rmdir(p)
        else:
            os.unlink(p)
    except OSError as exc:
        journal.append("kill_switch", {
            "event": "release_failed", "trigger": "manual", "source": "operator",
            "reason": f"delete failed: {exc.strerror or exc}", "operator": operator,
        })
        return ReleaseResult("release_failed", f"cannot delete {p.name}: {exc.strerror or exc}")
    return ReleaseResult("released", "the kill switch is released")
