"""The ``trada`` command line: argument parsing, exit codes and wiring."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, NoReturn, Sequence

from trada import __version__
from trada.alerts import LogAlertSink
from trada.broker import make_broker
from trada.canonical import canonical_dumps
from trada.certificate import basic_certificate_check
from trada.clock import FixedClock, SystemClock, WeekdayCalendar
from trada.config import ConfigError, TradaConfig, load_config, load_limits
from trada.journal import Journal, verify
from trada.killswitch import KillSwitchError, engage, is_engaged, release
from trada.models import ExitCode, Mode
from trada.session import SessionResult, SessionRunner
from trada.signals import FileSignalSource, NullOverlay, SessionInputsFile, StaticMarketData
from trada.state import StateDir, StateDirMissing, StateLocked
from trada.status import build_status, render_text


class UsageError(Exception):
    """A usage or config error: exit code 64."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:  # override the argparse exit code 2
        self.print_usage(sys.stderr)
        print(f"{self.prog}: error: {message}", file=sys.stderr)
        raise SystemExit(int(ExitCode.USAGE))


def _non_empty(value: str) -> str:
    if not value or not value.strip():
        raise argparse.ArgumentTypeError("must not be empty")
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(prog="trada", description="Trada trader core (paper trading only).")
    parser.add_argument("--version", action="version", version=f"trada {__version__}")
    parser.add_argument("--config", metavar="FILE", help="trada.toml (or TRADA_CONFIG)")
    parser.add_argument("--state-dir", metavar="DIR", help="state directory (or TRADA_STATE_DIR)")
    sub = parser.add_subparsers(dest="command", metavar="<command>", parser_class=_Parser)
    sub.required = True

    run = sub.add_parser("run", help="run a dry run or a paper session")
    group = run.add_mutually_exclusive_group(required=True)
    group.add_argument("--dry-run", action="store_true", help="check only; submit nothing")
    group.add_argument("--mode", choices=[m.value for m in Mode], help="session mode")
    # --inputs is checked in cmd_run, after the live refusal: a live request exits 3.
    run.add_argument("--inputs", metavar="FILE", help="session inputs JSON file (required)")

    status = sub.add_parser("status", help="show mode, kill switch, sessions and live blockers")
    status.add_argument("--json", action="store_true")

    kill = sub.add_parser("kill", help="engage the kill switch")
    kill.add_argument("--reason", required=True, type=_non_empty)
    kill.add_argument("--operator", type=_non_empty, default=None)

    rel = sub.add_parser("release", help="release the kill switch")
    rel.add_argument("--reason", required=True, type=_non_empty)
    rel.add_argument("--operator", required=True, type=_non_empty)

    journal = sub.add_parser("journal", help="journal commands")
    jsub = journal.add_subparsers(dest="journal_command", metavar="<journal command>",
                                  parser_class=_Parser)
    jsub.required = True
    jverify = jsub.add_parser("verify", help="verify the hash chain (read-only)")
    jverify.add_argument("--json", action="store_true")
    return parser


def _setting(value: str | None, env_name: str, label: str) -> str:
    result = value or os.environ.get(env_name)
    if not result:
        raise UsageError(f"{label} is required: use the option or set {env_name}")
    return result


def _state(args: argparse.Namespace) -> StateDir:
    return StateDir(_setting(args.state_dir, "TRADA_STATE_DIR", "--state-dir"))


def _config(args: argparse.Namespace) -> TradaConfig:
    return load_config(_setting(args.config, "TRADA_CONFIG", "--config"))


def _code_commit() -> str:
    return os.environ.get("TRADA_CODE_COMMIT") or "unknown"


def _out(text: str) -> None:
    print(text, flush=True)


def _err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def cmd_run(args: argparse.Namespace) -> int:
    requested = Mode.DRY_RUN if args.dry_run else Mode(args.mode)
    # An explicit live request is refused first, before any other check, and
    # nothing is read or journaled.
    if requested == Mode.LIVE:
        _err("refused: live mode is locked in this version")
        return ExitCode.BLOCKED
    if not args.inputs:
        raise UsageError("--inputs is required")
    config = _config(args)
    limits, limits_hash = load_limits(config.limits_path)
    if config.mode == Mode.LIVE:
        _err("refused: live mode is locked in this version")
        return ExitCode.BLOCKED
    if requested.rank > config.mode.rank:
        _err(f"refused: the config allows mode {config.mode.value} at most")
        return ExitCode.BLOCKED
    inputs_path = Path(args.inputs)
    if not inputs_path.is_file():
        raise UsageError(f"inputs file not found: {inputs_path}")
    state = _state(args)

    fixed_now = config.broker.simulated.fixed_now if config.broker.simulated else None
    session_clock = FixedClock(fixed_now) if fixed_now else SystemClock()
    journal = Journal(state.journal_dir, SystemClock())
    alerts = LogAlertSink(journal)
    inputs = SessionInputsFile(inputs_path)
    market_data = StaticMarketData(inputs)
    broker = make_broker(config, state=state, market_data=market_data, clock=session_clock)
    runner = SessionRunner(
        config=config, limits=limits, limits_hash=limits_hash, state=state, journal=journal,
        broker=broker, market_data=market_data, signal_source=FileSignalSource(inputs),
        overlay=NullOverlay(), certificate_check=basic_certificate_check,
        calendar=WeekdayCalendar(), clock=session_clock, alerts=alerts,
        package_version=__version__, code_commit=_code_commit())
    result = runner.run(requested)
    _print_run(result)
    return result.exit_code


def _print_run(result: SessionResult) -> None:
    if result.session_id is None:
        _out(f"outcome: none ({result.message})")
        return
    _out(f"session: {result.session_id}")
    _out(f"mode:    {result.mode.value}")
    dry = result.dry_run
    if dry is not None:
        _out("checks:")
        for check in dry.checks:
            mark = "ok" if check.ok else ("BLOCK" if check.blocking else "warn")
            _out(f"  [{mark}] {check.name}: {check.detail}")
        if dry.plan is not None:
            _out(f"plan:    {dry.plan.plan_hash} ({len(dry.plan.orders)} orders)")
            for order in dry.plan.orders:
                _out(f"  {order.side} {order.qty} {order.symbol} {order.order_type} "
                     f"ref={order.reference_price} id={dry.plan.client_order_id(order)}")
        if dry.report is not None:
            for breach in dry.report.breaches:
                _out(f"  BREACH {breach.rule} {breach.limit} symbol={breach.symbol} "
                     f"observed={breach.observed} allowed={breach.allowed}")
        if dry.certificate is not None:
            _out(f"certificate: {dry.certificate.status} (exploratory={dry.certificate.exploratory})")
    if result.halts:
        _out("halts:   " + ", ".join(result.halts))
    _out(f"outcome: {result.outcome}")


def cmd_status(args: argparse.Namespace) -> int:
    config = _config(args)
    limits, limits_hash = load_limits(config.limits_path)
    state = _state(args)
    status = build_status(state=state, config=config, limits_hash=limits_hash,
                          certificate_check=basic_certificate_check, clock=SystemClock(),
                          package_version=__version__, code_commit=_code_commit())
    if args.json:
        _out(json.dumps(status, indent=2, sort_keys=True, default=str))
    else:
        _out(render_text(status))
    return ExitCode.OK


def cmd_kill(args: argparse.Namespace) -> int:
    state = _state(args)
    clock = SystemClock()
    # 1. Create the KILL file first. Nothing here waits for the journal.
    event = engage(state.kill_path, clock=clock, source="operator", trigger="manual",
                   reason=args.reason, operator=args.operator)
    _out(f"kill switch {event}")
    # 2. Then journal and alert, as a best effort. This can wait for the
    #    journal lock, but the kill switch is already engaged.
    journal: Journal | None = None
    try:
        if verify(state.journal_dir).ok:
            journal = Journal(state.journal_dir, clock)
        else:
            _err("warning: the journal does not verify; the kill is not journaled")
    except Exception as exc:
        _err(f"warning: journal check failed: {exc}")
    if journal is not None:
        try:
            journal.append("operator_action", {"action": "kill", "operator": args.operator,
                                               "reason": args.reason})
            journal.append("kill_switch", {"event": event, "trigger": "manual", "source": "operator",
                                           "reason": args.reason, "operator": args.operator})
        except Exception as exc:
            _err(f"warning: the kill is not journaled: {exc}")
            journal = None
    try:
        LogAlertSink(journal).send("kill_switch", f"kill switch {event}: manual: {args.reason}")
    except Exception as exc:
        _err(f"warning: alert failed: {exc}")
    return ExitCode.OK


def cmd_release(args: argparse.Namespace) -> int:
    state = _state(args)
    with state.session_lock():
        if not is_engaged(state.kill_path):
            _out("not engaged")
            return ExitCode.BLOCKED
        result = verify(state.journal_dir)
        detail = ""
        if result.failure:
            detail = f"{result.failure.check} at {result.failure.file}:{result.failure.line}"
        outcome = release(state.kill_path, journal=Journal(state.journal_dir, SystemClock()),
                          operator=args.operator, reason=args.reason, verify_ok=result.ok,
                          verify_detail=detail)
    if outcome.status == "released":
        _out("kill switch released")
        return ExitCode.OK
    if outcome.status == "not_engaged":
        _out("not engaged")
        return ExitCode.BLOCKED
    if outcome.status == "journal_invalid":
        _err(f"refused: the journal does not verify ({outcome.detail})")
        return ExitCode.JOURNAL_INVALID
    _err(f"release failed: {outcome.detail}; the kill switch stays engaged")
    return ExitCode.INTERNAL


def cmd_journal_verify(args: argparse.Namespace) -> int:
    state = _state(args)
    result = verify(state.journal_dir)
    if args.json:
        _out(canonical_dumps(result.to_data()))
    elif result.ok:
        _out(f"ok: {result.records} records, last seq {result.last_seq}, last hash {result.last_hash}")
        for warning in result.warnings:
            _out(f"warning: {warning}")
    else:
        f = result.failure
        assert f is not None
        _out(f"FAILED: file {f.file} line {f.line} seq {f.seq} check {f.check}: {f.detail}")
    return ExitCode.OK if result.ok else ExitCode.JOURNAL_INVALID


COMMANDS: dict[str, Any] = {
    "run": cmd_run,
    "status": cmd_status,
    "kill": cmd_kill,
    "release": cmd_release,
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else int(ExitCode.USAGE)
    try:
        if args.command == "journal":
            return int(cmd_journal_verify(args))
        return int(COMMANDS[args.command](args))
    except (UsageError, ConfigError) as exc:
        _err(f"error: {exc}")
        return int(ExitCode.USAGE)
    except StateDirMissing as exc:
        _err(f"error: {exc}")
        return int(ExitCode.STATE_DIR)
    except StateLocked as exc:
        _err(f"error: {exc}")
        return int(ExitCode.STATE_DIR)
    except KillSwitchError as exc:
        _err(f"error: {exc}")
        return int(ExitCode.INTERNAL)
    except Exception as exc:
        _err(f"internal error: {type(exc).__name__}: {exc}")
        return int(ExitCode.INTERNAL)
