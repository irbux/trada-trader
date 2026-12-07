"""``trada status``: a read-only report and the list of what blocks live."""

from __future__ import annotations

from typing import Any

from trada.certificate import CertificateCheck, CertificateContext
from trada.clock import Clock
from trada.config import TradaConfig
from trada.journal import read_records, verify
from trada.killswitch import is_engaged, read_content
from trada.state import StateDir, clean_streak, summarize_sessions

LIVE_LOCKED = "Live mode is locked in this version."


REQUIRED_CLEAN_SESSIONS = 20


def live_blockers(*, certificate_status: str, streak: int, kill_engaged: bool,
                  journal_ok: bool) -> list[dict[str, Any]]:
    """The 6 conditions for live (trading pipeline spec, section 7).

    Conditions 4, 5 and 6 always show "blocked" in this version. This code
    does not implement live trading and does not read credentials.
    """
    return [
        {"condition": 1, "name": "certificate identity match",
         "state": "met" if certificate_status == "ok" else "blocked",
         "detail": f"certificate status is {certificate_status}"},
        {"condition": 2,
         "name": f"{REQUIRED_CLEAN_SESSIONS} clean paper sessions in a row from the same identity",
         # Blocked in this version: no session carries identity evidence yet.
         "state": "blocked",
         "detail": (f"needs {REQUIRED_CLEAN_SESSIONS} consecutive clean paper sessions from the "
                    f"same running identity; this version has no identity evidence "
                    f"(clean_streak is {streak})")},
        {"condition": 3, "name": "kill switch",
         "state": "met" if (not kill_engaged and journal_ok) else "blocked",
         "detail": f"kill_switch_engaged={kill_engaged} journal_ok={journal_ok}"},
        {"condition": 4, "name": "owner authorization file", "state": "blocked",
         "detail": "not met: live mode is locked in this version"},
        {"condition": 5, "name": "config plus environment switch", "state": "blocked",
         "detail": "not met: live mode is locked in this version"},
        {"condition": 6, "name": "live credentials", "state": "blocked",
         "detail": "not met: live mode is locked in this version"},
    ]


def build_status(*, state: StateDir, config: TradaConfig, limits_hash: str,
                 certificate_check: CertificateCheck, clock: Clock, package_version: str,
                 code_commit: str) -> dict[str, Any]:
    engaged = is_engaged(state.kill_path)
    verify_result = verify(state.journal_dir)
    try:
        records = read_records(state.journal_dir)
        records_error = None
    except Exception as exc:  # a damaged journal must not stop the report
        records = []
        records_error = f"{type(exc).__name__}: {exc}"
    sessions = list(summarize_sessions(records).values())
    last = sessions[-config.status.last_sessions:]
    streak = clean_streak(records) if verify_result.ok else 0
    cert = certificate_check(CertificateContext(
        path=state.relative(config.certificate.file), now=clock.now(), running_identity=None,
        max_age_days=config.certificate.max_age_days))
    journal = verify_result.to_data()
    if records_error:
        journal["read_error"] = records_error
    return {
        "state_dir": str(state.path),
        "config_path": str(config.path),
        "config_hash": config.config_hash,
        "limits_hash": limits_hash,
        "package_version": package_version,
        "code_commit": code_commit,
        "mode": config.mode.value,
        "broker_kind": config.broker.kind,
        "kill_switch": {"engaged": engaged,
                        "content": read_content(state.kill_path) if engaged else None},
        "journal": journal,
        "certificate": {"status": cert.status, "reasons": list(cert.reasons)},
        "sessions": [s.to_data() for s in reversed(last)],
        "clean_streak": streak,
        "live": {"locked": True, "message": LIVE_LOCKED,
                 "conditions": live_blockers(certificate_status=cert.status, streak=streak,
                                             kill_engaged=engaged, journal_ok=verify_result.ok)},
    }


def render_text(status: dict[str, Any]) -> str:
    lines = [
        f"state_dir:       {status['state_dir']}",
        f"config:          {status['config_path']}",
        f"config_hash:     {status['config_hash']}",
        f"limits_hash:     {status['limits_hash']}",
        f"package_version: {status['package_version']}",
        f"code_commit:     {status['code_commit']}",
        f"mode:            {status['mode']}",
        f"broker_kind:     {status['broker_kind']}",
    ]
    kill = status["kill_switch"]
    lines.append(f"kill_switch:     {'ENGAGED' if kill['engaged'] else 'not engaged'}")
    if kill["engaged"]:
        lines.append(f"  content:       {kill['content']}")
    journal = status["journal"]
    if journal["ok"]:
        lines.append(f"journal:         ok, {journal['records']} records, last seq {journal['last_seq']}")
    else:
        failure = journal["failure"] or {}
        lines.append(f"journal:         FAILED ({failure.get('check')} at "
                     f"{failure.get('file')}:{failure.get('line')})")
    for warning in journal["warnings"]:
        lines.append(f"  warning:       {warning}")
    lines.append(f"certificate:     {status['certificate']['status']}")
    lines.append("last sessions:")
    if not status["sessions"]:
        lines.append("  (none)")
    for s in status["sessions"]:
        lines.append(f"  {s['session_id']}  mode={s['mode']}  outcome={s['outcome']}  "
                     f"exploratory={s['exploratory']}  orders={s['orders']}")
    lines.append(f"clean_streak:    {status['clean_streak']}")
    lines.append("what blocks live:")
    lines.append(f"  {status['live']['message']}")
    for c in status["live"]["conditions"]:
        lines.append(f"  {c['condition']}. {c['name']}: {c['state']} ({c['detail']})")
    return "\n".join(lines)
