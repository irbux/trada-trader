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
from trada.backtest.engine import BacktestError
from trada.broker import make_broker
from trada.canonical import canonical_dumps
from trada.certificate import basic_certificate_check
from trada.clock import FixedClock, SystemClock, WeekdayCalendar
from trada.config import ConfigError, TradaConfig, load_config, load_limits, resolve_config_path
from trada.data.synthetic import SyntheticError
from trada.journal import Journal, verify
from trada.killswitch import KillSwitchError, engage, is_engaged, release
from trada.models import ExitCode, Mode
from trada.prereg import PreregError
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


def _non_negative_int(value: str) -> int:
    if not value.isascii() or not value.isdigit():
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    try:
        return int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a non-negative integer") from exc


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

    backtest = sub.add_parser("backtest", help="run a cost-aware backtest (synthetic or guarded real)",
                              allow_abbrev=False)
    backtest.add_argument("--prereg", metavar="FILE", required=True, help="registration TOML")
    bsource = backtest.add_mutually_exclusive_group(required=True)
    bsource.add_argument("--synthetic", metavar="FILE", help="seeded synthetic fixture")
    bsource.add_argument("--window", help="real-data window (guarded); only train-1")
    backtest.add_argument("--start", metavar="YYYY-MM-DD", help="synthetic start")
    backtest.add_argument("--end", metavar="YYYY-MM-DD", help="synthetic end")
    backtest.add_argument("--variant", default="all", help="grid order number or 'all'")
    backtest.add_argument("--pair", default="1,0", help="cost,delay pair: 1,0 | 2,0 | 1,1")
    backtest.add_argument("--json", action="store_true")

    research = sub.add_parser("research", help="research ledger commands")
    research.add_argument("--prereg", metavar="FILE", help="registration TOML (for init)")
    rsub = research.add_subparsers(dest="research_command", metavar="<research command>",
                                   parser_class=_Parser)
    rsub.required = True
    rsub.add_parser("init", help="start the run ledger (one time, by the owner)")
    rsub.add_parser("verify", help="check the ledger chain and compare it with the reports")

    fetch = sub.add_parser("fetch", help="download real data (refused before the build authorization)")
    fetch.add_argument("fetch_command", nargs="?", default="bars", choices=["bars", "check", "snapshot"])
    fetch.add_argument("--source", default="eodhd")
    fetch.add_argument("--registration", metavar="ID",
                       help="registration id (or TRADA_REGISTRATION); no default")
    fetch.add_argument(
        "--recover-unfinished",
        metavar="N",
        type=_non_negative_int,
        default=None,
        help="newest committed vintage number on origin/main (0 when none), for snapshot recovery",
    )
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


def _parse_pair(text: str) -> tuple[int, int]:
    parts = text.split(",")
    if len(parts) != 2:
        raise UsageError("--pair must be cost,delay (1,0 | 2,0 | 1,1)")
    try:
        return (int(parts[0]), int(parts[1]))
    except ValueError as exc:
        raise UsageError("--pair must be two integers") from exc


def _record_refused_real_run(research_dir: str | None, reason: str, *,
                             variant=None, window=None, pair=None) -> None:
    """When the ledger is available, record a refused real-run request as failed without
    a score (item 14, ruling L-6). The record names the requested variant, window and pair
    and is a terminal record of its own, with no start."""
    if not research_dir:
        return
    from trada.clock import SystemClock
    from trada.research.ledger import Ledger
    try:
        ledger = Ledger(research_dir, SystemClock())
        ok, _ = ledger.verify()
        if ok:
            ledger.append("run_failed", {"refused": True, "sequence": None, "error": reason,
                                         "variant": variant, "window": window, "pair": pair})
    except Exception:
        pass


def _record_parse_refusal(argv: Sequence[str]) -> None:
    """An identifiable real-backtest request that fails argument parsing records one
    run_failed when the ledger exists (S3, review 5 / SME 3): a missing value after
    --pair, an unknown option. The window itself is validated inside the handler.
    With allow_abbrev=False an abbreviated window is an unknown option, but the request
    is still an identifiable real backtest, so it is recorded too (X2, review 2)."""
    def is_window(a: str) -> bool:
        if not a.startswith("--"):
            return False
        base = a.split("=", 1)[0]
        return base == "--window" or (len(base) > 2 and "--window".startswith(base))

    has_window = any(is_window(a) for a in argv)
    if "backtest" not in argv or not has_window or "--synthetic" in argv:
        return

    def value(name: str, default=None):
        for i, a in enumerate(argv):
            if a == name:
                nxt = argv[i + 1] if i + 1 < len(argv) else None
                return nxt if nxt is not None and not nxt.startswith("--") else None
            if a.startswith(name + "="):
                return a.split("=", 1)[1]
        return default

    window = None
    for i, a in enumerate(argv):
        if is_window(a):
            if "=" in a:
                window = a.split("=", 1)[1]
            else:
                nxt = argv[i + 1] if i + 1 < len(argv) else None
                window = nxt if nxt is not None and not nxt.startswith("--") else None
            break

    _record_refused_real_run(os.environ.get("TRADA_RESEARCH_DIR"),
                             "the backtest arguments could not be parsed",
                             variant=value("--variant", "all"), window=window,
                             pair=value("--pair", "1,0"))


def _run_identity(prereg, approval, build, vintage, calendar, limits, sizing_config,
                  package_dir, window, pair, snapshot_digest, guard=None) -> dict:
    from trada.research.guard import settings_digest, source_tree_digest
    from trada.canonical import hash_canonical
    from trada.data.quality import SHV_FIRST_SESSION
    series = list(prereg.symbols)
    if prereg.risk_free_proxy and prereg.risk_free_proxy not in series:
        series = series + [prereg.risk_free_proxy]
    body = {
        "registration": prereg.id,
        "registration_sha256": prereg.sha256,
        "approval_sha256": approval.sha256,
        "build_sha256": build.sha256,
        "registration_commit": approval.proposal_commit,
        "code_commit": build.code_commit,
        # The run identity records TRADA_CODE_COMMIT of the image (item 3), trimmed.
        "image_code_commit": (os.environ.get("TRADA_CODE_COMMIT") or "").strip() or "unknown",
        "strategy": dict(prereg.raw["strategy"]),
        "grid_order": [list(g) for g in prereg.grid_order],
        "window": window,
        "pair": list(pair),
        "settings_digest": settings_digest(prereg, limits, sizing_config),
        "share_mode": prereg.sizing.share_mode,
        "quantity_step": str(prereg.sizing.quantity_step),
        "field_definitions_digest": hash_canonical(prereg.field_definitions),
        "universe": list(prereg.symbols),
        "benchmark": prereg.benchmark,
        "risk_free_proxy": prereg.risk_free_proxy,
        # Bind the actual source of each series and the rate-0 train-1 convention (SME 14).
        # The source comes from the accepted vintage entry: a schema-8 registration names
        # no vendor (draft section 4). For schema 7 the vintage source is the registered one.
        "series_sources": {s: vintage.source for s in series},
        # The first SHV trading session (2007-01-11), as in the snapshot and the coverage
        # check. The fetch request still starts at the inception 2007-01-05; the rate-0
        # convention below covers the time before it (PR #11 SME round 2, finding 2).
        "risk_free_proxy_first_session": SHV_FIRST_SESSION.isoformat(),
        "risk_free_train1_convention": "rate_zero_before_proxy_inception",
        "calendar": {"name": calendar.name, "version": calendar.version, "sha256": calendar.sha256},
        "vintage": vintage.number,
        "snapshot_digest": snapshot_digest,
        "source": vintage.source,
        **({"plan": vintage.plan} if prereg.schema == "trada/prereg/8" else {}),
        "source_tree_digest": source_tree_digest(package_dir),
        # The current resolutions, evidence and vintages-file hashes and the initial-state
        # digest, from the exact inputs the guard verified (A.10, finding 11 / SME 11).
        "resolutions_sha256": guard.resolutions_sha256 if guard is not None else None,
        "evidence_sha256": guard.evidence_sha256 if guard is not None else None,
        "vintages_sha256": guard.vintages_sha256 if guard is not None else None,
        "initial_state_digest": guard.initial_state_digest if guard is not None else None,
    }
    body["hash"] = hash_canonical(body)
    return body


def cmd_backtest(args: argparse.Namespace) -> int:
    from datetime import date as _date
    from trada.prereg import load_registration, load_resolutions, check_calendar
    from trada.research import runner
    from trada.backtest.engine import BacktestError

    # L-6: as soon as the command identifies a real-run request, every refusal writes one
    # run_failed with the requested variant, window and pair and no score, when the ledger
    # exists. The synthetic path keeps its own error behavior.
    is_real = not args.synthetic
    research_dir = os.environ.get("TRADA_RESEARCH_DIR")
    requested = {"variant": args.variant, "window": args.window, "pair": args.pair}

    def _refuse(reason: str) -> int:
        _err(f"refused: {reason}")
        _record_refused_real_run(research_dir, reason, **requested)
        return ExitCode.USAGE

    try:
        # One config lookup rule for init, preview, snapshot and run (L-9, SME 5):
        # the selected --config, else TRADA_CONFIG, else the config beside the prereg.
        config = load_config(resolve_config_path(getattr(args, "config", None),
                                                 Path(args.prereg).resolve().parent.parent))
        limits, _ = load_limits(config.limits_path)
        prereg = load_registration(args.prereg)
        calendar = runner.load_default_calendar()
        check_calendar(prereg, calendar)
        sizing = runner._sizing_from_config(config, prereg)
        pair = _parse_pair(args.pair)
    except Exception as exc:
        if is_real:
            return _refuse(str(exc))
        raise

    if args.synthetic:
        if not args.start or not args.end:
            raise UsageError("--synthetic needs --start and --end")
        fixture = runner.load_fixture(args.synthetic)
        try:
            start, end = _date.fromisoformat(args.start), _date.fromisoformat(args.end)
        except ValueError as exc:
            raise UsageError(f"--start and --end must be ISO dates (YYYY-MM-DD): {exc}") from exc

        if args.variant == "all":
            outcome = runner.run_synthetic_all(prereg, limits, sizing, calendar, fixture,
                                               start=start, end=end, pair=pair)
            selection = outcome["selection"]
            stress = outcome["stress_report"]
            if args.json:
                # One machine-readable object: the baseline selection over all six
                # variants and any requested stress result (finding 8, SME should-fix 9).
                payload = {
                    "source": "synthetic",
                    "selection": {
                        "baseline_pair": list(runner.BASELINE_PAIR),
                        "variants": [{"variant": number, "score": str(selection.scores[number]),
                                      "comparison_score": (str(selection.rounded[number])
                                                           if selection.rounded[number] is not None
                                                           else None),
                                      "eligible": selection.eligible[number]}
                                     for number in range(1, prereg.trials + 1)],
                        "winner": selection.winner,
                    },
                    "requested_pair": list(pair),
                    "stress": stress,
                }
                _out(canonical_dumps(payload))
                return ExitCode.OK
            _out("SYNTHETIC DATA")
            _out("selection: baseline pair (1, 0) training returns (A.5, A.6)")
            for number in range(1, prereg.trials + 1):
                score = selection.scores[number]
                mark = "eligible" if selection.eligible[number] else "cannot win"
                _out(f"variant {number}: score {score} ({mark})")
            _out(f"winner: {selection.winner}" if selection.winner is not None
                 else "winner: none (cannot certify)")
            if stress is not None:
                _out(f"stress pair {pair[0]},{pair[1]}: baseline winner {selection.winner}")
                from trada.backtest.report import render_text
                _out(render_text(stress))
            return ExitCode.OK

        report = runner.run_synthetic_variant(prereg, limits, sizing, calendar, fixture,
                                              start=start, end=end, variant=int(args.variant), pair=pair)
        if args.json:
            _out(canonical_dumps(report))
        else:
            from trada.backtest.report import render_text
            _out(render_text(report))
        return ExitCode.OK

    # Real data: only train-1 and the pair (1, 0), through the guard. No date overrides.
    try:
        if pair != (1, 0):
            return _refuse("real data allows only the pair (1, 0)")
        if args.start or args.end:
            return _refuse("real data takes no date options; the window is registered")
        # The window is validated here, not by argparse choices, so a mistyped window
        # records one refusal like every other real-request error (S3, SME 3).
        if args.window != "train-1":
            return _refuse(f"window {args.window!r} is not the registered real-data window train-1")
        if not research_dir:
            _err("refused: TRADA_RESEARCH_DIR is required for a real-data run")
            return ExitCode.USAGE
        # A real run must be traceable to the deployed build (review 12 / SME 12). The
        # placeholder "unknown" and whitespace are not a populated image commit (S5).
        image_commit = (os.environ.get("TRADA_CODE_COMMIT") or "").strip()
        if not image_commit or image_commit == "unknown":
            return _refuse("a real-data run requires a populated image commit identifier TRADA_CODE_COMMIT")
        import trada.research.guard as guard
        import trada as _trada
        # The shared source_url validator lives in trada_fetch (the core package holds no
        # urllib import); the guard receives it injected so both gates use one function (X1).
        from trada_fetch.source_url import validate_source_url
        package_dir = Path(_trada.__file__).resolve().parent
        # The registration and authorizations come from the --prereg folder. The addendum
        # removes the fixed checkout path and the git proofs; the guard binds the hashes.
        prereg_dir = Path(args.prereg).resolve().parent
        # The id is the file stem of --prereg, and it must equal the id in the file
        # (draft 3.2); the guard then selects the 6 files of that id.
        from trada.prereg import check_registration_file_name
        try:
            check_registration_file_name(args.prereg, prereg)
        except PreregError as exc:
            return _refuse(str(exc))
        result = guard.authorize_real_run(prereg_dir=prereg_dir, registration_id=prereg.id,
                                          limits=limits, sizing_config=config.sizing,
                                          allowed_symbols=limits.allowed_symbols, calendar=calendar,
                                          research_dir=research_dir, package_dir=package_dir,
                                          window=args.window, pair=pair,
                                          requested_path=args.prereg,
                                          source_url_validator=validate_source_url)
        if not result.ok:
            for error in result.errors:
                _err(f"guard: {error}")
            return _refuse("; ".join(result.errors))
        # The guard authorized the run: use the inputs it verified, parsed once (R3, R-8).
        # The variant list, trial count and sizing come only from this registration;
        # a --prereg that differs from the approved bytes was refused above (B1).
        prereg = result.registration
        sizing = runner._sizing_from_config(config, prereg)
        # The requested variant must be in the registered grid before any start record.
        if args.variant != "all":
            try:
                requested_variant = int(args.variant)
            except ValueError:
                return _refuse(f"variant {args.variant!r} is not an integer")
            if not 1 <= requested_variant <= prereg.trials:
                return _refuse(f"variant {requested_variant} is outside the registered grid 1..{prereg.trials}")
            variants = [requested_variant]
        else:
            variants = list(range(1, prereg.trials + 1))
        vintage = result.vintage
        approval = result.approval
        build = result.build
        identity = _run_identity(prereg, approval, build, vintage, calendar, limits, config.sizing,
                                 package_dir, args.window, pair, vintage.snapshot_digest, guard=result)
        from trada.clock import SystemClock
        from trada.research.ledger import Ledger
        from trada.canonical import hash_canonical
        ledger = Ledger(research_dir, SystemClock())
        from trada.backtest.report import render_text
        from trada.research.selection import select_winner
        outcomes = []
        displays = []
        for variant in variants:
            run_identity = {**identity, "variant": variant}
            # The dated parameter schedule is part of the run identity (A.10, finding 11).
            schedule = runner._param_schedule(calendar, runner.TRAIN_START, prereg.variant_params(variant))
            run_identity["param_schedule"] = [[d.isoformat(), dict(p)] for d, p in schedule]
            run_identity["hash"] = hash_canonical({k: v for k, v in run_identity.items() if k != "hash"})
            started = ledger.append("run_started", {"identity": run_identity, "variant": variant,
                                                    "window": args.window, "pair": list(pair)})
            seq = started["seq"]
            reports_dir = Path(research_dir) / "reports" / str(seq)
            try:
                report, outcome = runner.run_real_window(prereg, limits, sizing, calendar,
                                                         history=result.history, variant=variant)
                outcomes.append(outcome)
                # L-6: only this guarded, ledger-backed entry point labels the result as
                # real data. The internal calculation returns an unlabeled report.
                report["source"] = vintage.source
                if prereg.schema == "trada/prereg/8":
                    # Draft test 28: a schema-8 run records the source and the plan of the
                    # accepted vintage (PR #11 review round 1, finding 5). Base-trend-001
                    # keeps its identity unchanged.
                    report["plan"] = vintage.plan
                report["synthetic"] = False
                report["real_data"] = True
                report["identity"] = run_identity
                report["vintage"] = vintage.number
                report["snapshot_digest"] = vintage.snapshot_digest
                report["retrieval_time"] = vintage.retrieval_time
                # Digest the exact immutable report; the completion receipt is separate (R9/S11).
                report_digest = hash_canonical(report)
                if reports_dir.exists():
                    raise RuntimeError(f"report directory {reports_dir} already exists; no overwrite")
                reports_dir.mkdir(parents=True)
                (reports_dir / "report.json").write_text(canonical_dumps(report), encoding="utf-8")
                completed = ledger.append("run_completed", {"sequence": seq, "report_digest": report_digest})
            except Exception as exc:
                ledger.append("run_failed", {"sequence": seq, "error": str(exc)})
                _err(f"run failed: {exc}")
                return ExitCode.DATA if isinstance(exc, BacktestError) else ExitCode.INTERNAL
            displays.append({**report, "ledger": {"sequence": seq, "head": completed["hash"]}})
            if not args.json:
                _out(render_text(displays[-1]))
        if args.variant == "all":
            # Select once from the six baseline (1, 0) training results; report the verdict
            # separately from the individual reports (A.5, A.6, SME 1 / R10 / finding 10).
            selection = select_winner(outcomes)
            selection_payload = {
                "baseline_pair": list(runner.BASELINE_PAIR),
                "variants": [{"variant": n, "score": str(selection.scores[n]),
                              "comparison_score": (str(selection.rounded[n])
                                                   if selection.rounded[n] is not None else None),
                              "eligible": selection.eligible[n]}
                             for n in range(1, prereg.trials + 1)],
                "winner": selection.winner, "cannot_certify": selection.cannot_certify}
            if args.json:
                # One JSON document for the whole real --variant all output (review 15).
                _out(canonical_dumps({"selection": selection_payload, "results": displays}))
            else:
                _out("selection: baseline pair (1, 0) training returns (A.5, A.6)")
                for n in range(1, prereg.trials + 1):
                    mark = "eligible" if selection.eligible[n] else "cannot win"
                    _out(f"variant {n}: score {selection.scores[n]} ({mark})")
                _out(f"winner: {selection.winner}" if selection.winner is not None
                     else "winner: none (cannot certify)")
        elif args.json:
            _out(canonical_dumps(displays[0]))
        return ExitCode.OK
    except Exception as exc:
        return _refuse(str(exc))


def cmd_research(args: argparse.Namespace) -> int:
    from trada.clock import SystemClock
    from trada.research.ledger import Ledger, init_ledger
    research_dir = os.environ.get("TRADA_RESEARCH_DIR")
    if not research_dir:
        raise UsageError("TRADA_RESEARCH_DIR is required")
    if args.research_command == "init":
        from trada.prereg import load_registration
        prereg_path = Path(args.prereg) if getattr(args, "prereg", None) else None
        if prereg_path is None:
            raise UsageError("research init needs --prereg")
        prereg = load_registration(prereg_path)
        from trada.prereg import check_registration_file_name
        try:
            check_registration_file_name(prereg_path, prereg)
        except PreregError as exc:
            _err(f"research init: {exc}")
            return ExitCode.USAGE
        # A.11 / Q1: the ledger is initialized only after the reviewed build (commit 3)
        # is committed. A registration alone is not enough (finding 1 / SME 6).
        from trada.research.guard import check_fetch_authorization
        from trada.config import load_config, load_limits
        import trada as _trada
        prereg_dir = prereg_path.resolve().parent
        # The effective settings come from the operative config (the selected --config),
        # not the registration (review 7 / SME 11, ruling L-9). The same lookup rule as
        # preview, snapshot and run (SME 5). A missing [sizing] table is refused.
        try:
            config = load_config(resolve_config_path(getattr(args, "config", None), prereg_dir.parent))
            limits, _ = load_limits(config.limits_path)
            sizing = config.sizing
        except Exception as exc:
            _err(f"research init: the operative config is missing or invalid: {exc}")
            return ExitCode.USAGE
        if sizing is None:
            _err("research init: the operative config has no [sizing] table; the registered sizing is required")
            return ExitCode.USAGE
        # The selected --prereg must resolve to the approved bytes; the ledger genesis
        # names only that registration (B1, review 1 / SME 2).
        errors, _approved = check_fetch_authorization(prereg_dir=prereg_dir,
                                           research_dir=research_dir,
                                           package_dir=Path(_trada.__file__).resolve().parent,
                                           registration_id=prereg.id,
                                           limits=limits, sizing_config=sizing,
                                           need_ledger=False, requested_path=prereg_path)
        if errors:
            for error in errors:
                _err(f"research init: {error}")
            return ExitCode.USAGE
        record = init_ledger(research_dir, SystemClock(), prereg.id, prereg.sha256)
        _out(f"ledger started: identity {record['hash']}")
        return ExitCode.OK
    ledger = Ledger(research_dir, SystemClock())
    ok, detail = ledger.verify()
    if not ok:
        _err(f"ledger FAILED: {detail}")
        return ExitCode.JOURNAL_INVALID
    reports_ok, reports_detail = ledger.verify_reports(Path(research_dir) / "reports")
    if not reports_ok:
        _err(f"ledger reports FAILED: {reports_detail}")
        return ExitCode.JOURNAL_INVALID
    head = ledger.head()
    _out(f"ok: {len(ledger.records())} records, head {head['hash'] if head else None}")
    return ExitCode.OK


def cmd_fetch(args: argparse.Namespace) -> int:
    # Only this handler imports trada_fetch, and only when the command runs (C.2, T47).
    import trada_fetch
    # L-9: fetch honors the selected --config (or TRADA_CONFIG) the same way the run does.
    config_path = getattr(args, "config", None) or os.environ.get("TRADA_CONFIG")
    return int(trada_fetch.main(
        args.fetch_command,
        source=args.source,
        config_path=config_path,
        registration=getattr(args, "registration", None),
        recover_unfinished=getattr(args, "recover_unfinished", None),
    ))


COMMANDS: dict[str, Any] = {
    "run": cmd_run,
    "status": cmd_status,
    "kill": cmd_kill,
    "release": cmd_release,
    "backtest": lambda args: cmd_backtest(args),
    "research": lambda args: cmd_research(args),
    "fetch": lambda args: cmd_fetch(args),
}


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        code = int(exc.code) if isinstance(exc.code, int) else int(ExitCode.USAGE)
        if code == int(ExitCode.USAGE):
            _record_parse_refusal(argv)
        return code
    try:
        if args.command == "journal":
            return int(cmd_journal_verify(args))
        return int(COMMANDS[args.command](args))
    except (UsageError, ConfigError) as exc:
        _err(f"error: {exc}")
        return int(ExitCode.USAGE)
    except PreregError as exc:
        _err(f"registration error: {exc}")
        return int(ExitCode.USAGE)
    except BacktestError as exc:
        _err(f"data error: {exc}")
        return int(ExitCode.DATA)
    except SyntheticError as exc:
        _err(f"data error: {exc}")
        return int(ExitCode.DATA)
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
