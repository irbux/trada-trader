"""Session runner: preflight, dry run, submission, reconciliation.

``SessionRunner`` gets every dependency through its constructor. ``submit`` is
the only function that calls ``broker.submit_order``, and it accepts only a plan
that the dry run checked and journaled.
"""

from __future__ import annotations

import sys
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Iterator, Mapping, TypeVar

from trada.alerts import AlertSink
from trada.broker.base import (
    Broker,
    BrokerError,
    BrokerRejected,
    BrokerUnavailable,
    ReadOnlyBroker,
)
from trada.canonical import hash_canonical
from trada.certificate import CertificateCheck, CertificateContext, CertificateResult
from trada.clock import UTC, Clock, MarketCalendar, in_window, parse_ts
from trada.clock import session_date as calc_session_date
from trada.config import Limits, TradaConfig
from trada.journal import Journal, verify
from trada.killswitch import engage, is_engaged
from trada.models import (
    AccountSnapshot,
    BrokerOrder,
    ExitCode,
    Mode,
    OrderRequest,
    Outcome,
    Plan,
    Position,
    Quote,
    RuleReport,
)
from trada.planner import PlanError, build_plan
from trada.reconcile import JournaledFill, JournaledOrder, fill_value, reconcile
from trada.rules import check_account, check_plan
from trada.signals import InputsError, MarketData, OverlaySource, SignalSource
from trada.state import GOOD_OUTCOMES, StateDir, peak_equity, summarize_sessions

T = TypeVar("T")
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
ZERO = Decimal(0)


class BrokerErrorsExceeded(Exception):
    """``max_consecutive_errors`` broker errors in a row."""


class SubmissionRefused(Exception):
    """``submit`` refuses the plan."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason
        self.detail = detail


class PlanStale(SubmissionRefused):
    def __init__(self, detail: str = "") -> None:
        super().__init__("plan_stale", detail)


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    blocking: bool
    detail: str

    def to_data(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "blocking": self.blocking, "detail": self.detail}


@dataclass
class _Attempt:
    """Broker errors in a row for one order."""

    errors: int = 0


@dataclass(frozen=True)
class CheckedPlan:
    """A plan that the dry run checked and journaled. Only the runner creates one."""

    plan: Plan
    plan_hash: str
    clean: bool
    plan_seq: int
    checked_at: datetime
    session_id: str


@dataclass
class Session:
    session_id: str
    mode: Mode
    session_date: date
    started_at: datetime
    prior_records: list[dict[str, Any]]
    halts: list[str] = field(default_factory=list)
    kill_events: int = 0
    exploratory: bool = True
    submission_started: bool = False
    peak_equity: Decimal | None = None
    orders_planned: int = 0
    orders_filled: int = 0
    submitted_plan: Plan | None = None
    handled: list[str] = field(default_factory=list)
    settled: bool = False


@dataclass
class DryRunResult:
    clean: bool
    checks: list[Check]
    blocking: list[str]
    plan: Plan | None = None
    report: RuleReport | None = None
    checked: CheckedPlan | None = None
    halted: bool = False
    certificate: CertificateResult | None = None


@dataclass
class SubmitResult:
    handled: list[str] = field(default_factory=list)
    halt_reason: str | None = None


@dataclass
class SessionResult:
    session_id: str | None
    mode: Mode
    outcome: str | None
    exit_code: int
    exploratory: bool = True
    halts: list[str] = field(default_factory=list)
    dry_run: DryRunResult | None = None
    message: str = ""


class SessionRunner:
    def __init__(self, *, config: TradaConfig, limits: Limits, limits_hash: str, state: StateDir,
                 journal: Journal, broker: Broker, market_data: MarketData,
                 signal_source: SignalSource, overlay: OverlaySource,
                 certificate_check: CertificateCheck, calendar: MarketCalendar, clock: Clock,
                 alerts: AlertSink, package_version: str, code_commit: str,
                 clock_kind: str | None = None) -> None:
        self.config = config
        self.limits = limits
        self.limits_hash = limits_hash
        self.state = state
        self.journal = journal
        self.broker = broker
        self.market_data = market_data
        self.signal_source = signal_source
        self.overlay = overlay
        self.certificate_check = certificate_check
        self.calendar = calendar
        self.clock = clock
        self.alerts = alerts
        self.package_version = package_version
        self.code_commit = code_commit
        self.clock_kind = clock_kind or getattr(clock, "kind", "system")
        # The session that this runner opened and whose session lock it holds now.
        self._active_session_id: str | None = None

    # ------------------------------------------------------------------ helpers

    def _append(self, session: Session | None, record_type: str, data: Mapping[str, Any]) -> dict[str, Any]:
        return self.journal.append(record_type, data, session_id=session.session_id if session else None)

    def _halt(self, session: Session, reason: str, detail: str, **extra: Any) -> None:
        self._append(session, "halt", {"reason": reason, "detail": detail, **extra})
        session.halts.append(reason)
        self.alerts.send("halt", f"{reason}: {detail}", session_id=session.session_id)

    def _engage(self, session: Session, trigger: str, reason: str) -> None:
        engage(self.state.kill_path, clock=self.clock, source="auto", trigger=trigger,
               reason=reason, session_id=session.session_id, journal=self.journal,
               alerts=self.alerts)
        session.kill_events += 1

    def _call(self, fn: Callable[[], T]) -> T:
        """Call the broker. Retry ``BrokerUnavailable``; too many in a row raise."""
        errors = 0
        while True:
            try:
                return fn()
            except BrokerUnavailable as exc:
                errors += 1
                if errors >= self.config.broker.max_consecutive_errors:
                    raise BrokerErrorsExceeded(f"{errors} broker errors in a row: {exc}") from exc
                self.clock.sleep(float(self.config.broker.retry_delay_seconds))

    # ------------------------------------------------------------------ session

    @contextmanager
    def open_session(self, mode: Mode) -> Iterator[Session | None]:
        """Steps 2 to 4: take the lock, verify the journal, journal ``session_start``.

        Yield ``None`` when the journal does not verify. In that case the kill
        switch is engaged and nothing is appended.
        """
        if mode not in (Mode.DRY_RUN, Mode.PAPER):
            raise ValueError(f"mode {mode.value!r} is refused")
        with self.state.session_lock():
            # Read persistent broker state only now, while this run holds the lock.
            refresh = getattr(self.broker, "refresh", None)
            if callable(refresh):
                refresh()
            result = verify(self.state.journal_dir)
            if not result.ok:
                failure = result.failure
                detail = f"{failure.check} at {failure.file}:{failure.line}" if failure else "unknown"
                engage(self.state.kill_path, clock=self.clock, source="auto",
                       trigger="journal_invalid", reason=f"journal does not verify: {detail}",
                       journal=None, alerts=self.alerts, journal_alert=False)
                yield None
                return
            records = self.journal.records()
            now = self.clock.now()
            day = calc_session_date(now, self.config.session.timezone)
            count = sum(1 for r in records if r.get("type") == "session_start"
                        and (r.get("data") or {}).get("session_date") == day.isoformat()
                        and (r.get("data") or {}).get("mode") == mode.value)
            session = Session(
                session_id=f"{day.isoformat()}-{mode.value}-{count + 1:02d}",
                mode=mode, session_date=day, started_at=now, prior_records=records,
                peak_equity=peak_equity(records),
            )
            self._append(session, "session_start", {
                "session_date": day.isoformat(),
                "mode": mode.value,
                "broker_kind": self.broker.kind,
                "clock": self.clock_kind,
                "now": now,
                "config_hash": self.config.config_hash,
                "limits_hash": self.limits_hash,
                "package_version": self.package_version,
                "code_commit": self.code_commit,
            })
            self._active_session_id = session.session_id
            try:
                yield session
            finally:
                self._active_session_id = None

    def end_session(self, session: Session, outcome: Outcome) -> None:
        self._append(session, "session_end", {
            "outcome": outcome.value,
            "exploratory": session.exploratory,
            "orders_planned": session.orders_planned,
            "orders_filled": session.orders_filled,
        })

    def run(self, mode: Mode) -> SessionResult:
        """Run one session in mode dry run or paper."""
        with self.open_session(mode) as session:
            if session is None:
                return SessionResult(None, mode, None, ExitCode.JOURNAL_INVALID,
                                     message="the journal does not verify; the kill switch is engaged")
            dry: DryRunResult | None = None
            try:
                outcome, code, dry = self._execute(session)
            except BrokerErrorsExceeded as exc:
                self._engage(session, "broker_errors", str(exc))
                self._halt(session, "broker_errors", str(exc))
                outcome, code = Outcome.HALTED, ExitCode.BLOCKED
            except Exception as exc:  # any surprise ends the session in the safe direction
                detail = f"{type(exc).__name__}: {exc}"
                self._halt(session, "internal_error", detail)
                if session.submission_started:
                    self._engage(session, "internal_error", detail)
                outcome, code = Outcome.HALTED, ExitCode.INTERNAL
            if session.submission_started and not session.settled:
                self._settle_after_halt(session)
            self.end_session(session, outcome)
            return SessionResult(session.session_id, mode, outcome.value, int(code),
                                 session.exploratory, list(session.halts), dry)

    def _settle_after_halt(self, session: Session) -> None:
        """Best effort after an error halt during or after submission.

        Read the final state of every order of the plan that is at the broker,
        journal the fills, take the post-session snapshot and reconcile. The
        kill switch stays engaged whatever this finds. A failure here is
        journaled and does not raise: the next run then recovers the session,
        because it has no reconciliation record.
        """
        plan = session.submitted_plan
        try:
            if plan is None:
                return
            handled = list(session.handled)
            for order in plan.orders:
                cid = plan.client_order_id(order)
                if cid in handled:
                    continue
                found = self._call(lambda cid=cid: self.broker.get_order_by_client_id(cid))
                if found is not None:
                    self._append(session, "order", {
                        "client_order_id": cid, "event": "exists", "status": found.status,
                        "broker_order_id": found.broker_order_id, "symbol": found.symbol,
                        "side": found.side, "qty": found.qty, "order_type": found.order_type,
                        "time_in_force": found.time_in_force, "limit_price": found.limit_price})
                    handled.append(cid)
            session.handled = handled
            self._await_final(session, plan, handled)
            self._post_session(session)
            session.settled = True
        except Exception as exc:
            detail = f"settle after halt failed: {type(exc).__name__}: {exc}"
            try:
                self._halt(session, "internal_error", detail)
            except Exception as journal_exc:  # the journal itself may be the problem
                print(f"warning: {detail}; not journaled: {journal_exc}", file=sys.stderr)

    def _execute(self, session: Session) -> tuple[Outcome, int, DryRunResult | None]:
        mode = session.mode
        # Step 5: kill switch.
        if is_engaged(self.state.kill_path):
            self._halt(session, "kill_switch_engaged", "the kill switch is engaged; nothing runs")
            outcome = Outcome.HALTED if mode == Mode.PAPER else Outcome.DRY_RUN_BLOCKED
            return outcome, ExitCode.KILL_SWITCH, None

        # Step 6: earlier sessions.
        summaries = summarize_sessions(session.prior_records)
        # A submission with no session end, or with no reconciliation record,
        # needs recovery.
        interrupted = [s for s in summaries.values()
                       if s.submission_started and (not s.ended or not s.reconciled)
                       and not s.recovered]
        if interrupted:
            # Engage first: a failure in the recovery lookups below cannot undo it.
            ids = ", ".join(s.session_id for s in interrupted)
            self._engage(session, "interrupted_session",
                         f"session(s) {ids} started a submission and did not end")
            for earlier in interrupted:
                self._recover(session, earlier.session_id, earlier.client_order_ids)
            return Outcome.HALTED, ExitCode.BLOCKED, None
        done = [s for s in summaries.values()
                if s.mode == Mode.PAPER.value and s.session_date == session.session_date.isoformat()
                and (s.submission_started or (s.ended and s.outcome in GOOD_OUTCOMES))]
        if done and mode == Mode.PAPER:
            good = any(s.ended and s.outcome in GOOD_OUTCOMES for s in done)
            return Outcome.ALREADY_DONE, ExitCode.OK if good else ExitCode.BLOCKED, None

        # Steps 7 to 10: the dry run.
        dry = self.dry_run(session, already_done=[s.session_id for s in done])
        if dry.halted:
            return Outcome.HALTED, ExitCode.BLOCKED, dry
        if mode == Mode.DRY_RUN:
            if dry.clean:
                return Outcome.DRY_RUN_CLEAN, ExitCode.OK, dry
            return Outcome.DRY_RUN_BLOCKED, ExitCode.BLOCKED, dry

        # Step 12: paper with a dry run that is not clean.
        if not dry.clean or dry.checked is None:
            if dry.report is not None and not dry.report.passed:
                self._halt(session, "plan_rejected",
                           f"{len(dry.report.breaches)} limit breach(es); nothing is submitted")
            else:
                self._halt(session, "preflight_failed",
                           "blocking: " + ", ".join(dry.blocking) + "; nothing is submitted")
            return Outcome.HALTED, ExitCode.BLOCKED, dry

        # Steps 13 to 15: submit and wait.
        if dry.checked.plan.orders:
            try:
                result = self.submit(session, dry.checked)
            except PlanStale as exc:
                self._halt(session, "plan_stale", exc.detail)
                return Outcome.HALTED, ExitCode.BLOCKED, dry
            except SubmissionRefused as exc:
                self._halt(session, "plan_rejected", str(exc))
                return Outcome.HALTED, ExitCode.BLOCKED, dry
            self._await_final(session, dry.checked.plan, result.handled)

        # Steps 16 and 17: reconcile and check the account.
        self._post_session(session)
        session.settled = True
        if is_engaged(self.state.kill_path):
            # An operator kill during the last order or the reconciliation.
            self._halt(session, "kill_switch_engaged",
                       "the kill switch is engaged at the end of the session")
        if session.halts or session.kill_events:
            return Outcome.HALTED, ExitCode.BLOCKED, dry
        if dry.checked.plan.orders:
            return Outcome.CLEAN, ExitCode.OK, dry
        return Outcome.NO_CHANGE, ExitCode.OK, dry

    def _recover(self, session: Session, earlier_id: str, client_order_ids: list[str]) -> None:
        for cid in client_order_ids:
            order = self._call(lambda cid=cid: self.broker.get_order_by_client_id(cid))
            data: dict[str, Any] = {"client_order_id": cid, "event": "recovered",
                                    "recovered_session_id": earlier_id}
            if order is None:
                data.update({"status": "not_found", "broker_order_id": None})
            else:
                data.update(order.to_data())
            self._append(session, "order", data)
        self._halt(session, "interrupted_session",
                   f"session {earlier_id} was interrupted; an operator must check it",
                   recovered_session_id=earlier_id)

    # ------------------------------------------------------------------ dry run

    def dry_run(self, session: Session, already_done: list[str] | None = None) -> DryRunResult:
        """Steps 7 to 10. It uses ``ReadOnlyBroker`` only."""
        cfg = self.config
        broker = ReadOnlyBroker(self.broker)
        now = self.clock.now()
        checks: list[Check] = []

        # Calendar.
        day_ok = self.calendar.is_session_day(session.session_date)
        window_ok = in_window(now, cfg.session.timezone, cfg.session.window_start, cfg.session.window_end)
        checks.append(Check("calendar", day_ok and window_ok, True,
                            f"session_day={day_ok} in_window={window_ok}"))

        # Broker connectivity.
        try:
            broker_clock = self._call(broker.get_clock)
            checks.append(Check("broker_connectivity", True, True, "get_clock answered"))
            checks.append(Check("broker_market_open", bool(broker_clock.is_open), True,
                                f"broker clock is_open={broker_clock.is_open}"))
        except BrokerError as exc:
            checks.append(Check("broker_connectivity", False, True, str(exc)))

        # Account state.
        account: AccountSnapshot | None = None
        positions: Mapping[str, Position] = {}
        try:
            account = self._call(broker.get_account)
            positions = self._call(broker.get_positions)
            open_orders = self._call(lambda: broker.list_orders(since=EPOCH, open_only=True))
            problems = []
            if account.status != "active":
                problems.append(f"status={account.status}")
            if account.trading_blocked:
                problems.append("trading_blocked")
            if not account.equity > ZERO:
                problems.append(f"equity={account.equity}")
            if account.cash < ZERO:
                problems.append(f"cash={account.cash}")
            if open_orders:
                problems.append(f"open_orders={len(open_orders)}")
            checks.append(Check("account", not problems, True, ", ".join(problems) or "ok"))
        except BrokerError as exc:
            account = None
            checks.append(Check("account", False, True, str(exc)))

        # Inputs (loaded before the certificate check, which needs the running identity).
        base = None
        inputs_problems: list[str] = []
        try:
            base = self.signal_source.base_weights(session.session_date, now)
        except InputsError as exc:
            inputs_problems.append(str(exc))

        # Certificate hook.
        cert = self.certificate_check(CertificateContext(
            path=self.state.relative(cfg.certificate.file), now=now,
            running_identity=base.identity if base is not None else None,
            max_age_days=cfg.certificate.max_age_days))
        session.exploratory = cert.exploratory
        self._append(session, "certificate_check", cert.to_data())
        checks.append(Check("certificate", not cert.blocks_paper, True, cert.status))

        quotes: Mapping[str, Quote] = {}
        if base is not None:
            symbols = sorted(set(base.weights) | set(positions))
            try:
                quotes = self.market_data.quotes(symbols)
            except InputsError as exc:
                inputs_problems.append(str(exc))
            max_w = timedelta(seconds=cfg.freshness.max_weights_age_seconds)
            max_p = timedelta(seconds=cfg.freshness.max_price_age_seconds)
            if base.as_of > now:
                inputs_problems.append("weights as_of is in the future")
            elif now - base.as_of > max_w:
                inputs_problems.append("weights are too old")
            for symbol in symbols:
                quote = quotes.get(symbol)
                if quote is None:
                    if base.weights.get(symbol, ZERO) > ZERO or symbol in positions:
                        inputs_problems.append(f"no price for {symbol}")
                    continue
                if quote.as_of > now:
                    inputs_problems.append(f"price for {symbol} is in the future")
                elif now - quote.as_of > max_p:
                    inputs_problems.append(f"price for {symbol} is too old")
            described: list[dict[str, Any]] = []
            for source in (self.signal_source, self.market_data):
                describe = getattr(source, "describe_inputs", None)
                if describe is not None:
                    for item in describe():
                        if item not in described:
                            described.append(item)
            self._append(session, "inputs", {
                "inputs": described,
                "prices": {s: {"price": q.price, "as_of": q.as_of} for s, q in sorted(quotes.items())},
            })
            self._append(session, "base_weights", {
                "weights": dict(sorted(base.weights.items())), "as_of": base.as_of,
                "source": base.source})
            overlay = self.overlay.multipliers(session.session_date, symbols, now)
            self._append(session, "overlay", {
                "mode": getattr(self.overlay, "mode", "unknown"),
                "symbols": {s: {"run_id": r.run_id, "multiplier": r.multiplier, "reason": r.reason}
                            for s, r in sorted(overlay.items())}})
            # trada-0003 does not apply an overlay. A multiplier other than 1 blocks.
            if any(r.multiplier != Decimal(1) for r in overlay.values()):
                inputs_problems.append("an overlay multiplier is not 1; overlays are not supported yet")
        checks.append(Check("inputs", not inputs_problems, True,
                            "; ".join(inputs_problems) or "ok"))
        if already_done:
            checks.append(Check("already_done", False, True,
                                "a paper session for this date is done: " + ", ".join(already_done)))
        self._append(session, "preflight", {"checks": [c.to_data() for c in checks]})

        # Account snapshot and account checks (A1, A2).
        if account is not None:
            peak = account.equity if session.peak_equity is None else max(session.peak_equity, account.equity)
            session.peak_equity = peak
            self._snapshot(session, "pre_session", account, positions, peak)
            account_report = check_account(account, peak, self.limits)
            if not account_report.passed:
                for breach in account_report.breaches:
                    self._append(session, "limit_breach", breach.to_data())
                rules = {b.rule for b in account_report.breaches}
                trigger = "daily_loss_limit" if "A1" in rules else "max_drawdown"
                detail = "; ".join(f"{b.limit} observed={b.observed} allowed={b.allowed}"
                                   for b in account_report.breaches)
                self._engage(session, trigger, detail)
                self._halt(session, trigger, detail)
                blocking = [c.name for c in checks if c.blocking and not c.ok] + ["account_limits"]
                return DryRunResult(False, checks, blocking, halted=True, certificate=cert)

        blocking = [c.name for c in checks if c.blocking and not c.ok]

        # Plan.
        plan: Plan | None = None
        report: RuleReport | None = None
        plan_seq: int | None = None
        if account is not None and base is not None:
            try:
                plan = build_plan(session.session_date, base.weights, quotes, account, positions,
                                  cfg.session.order_type, cfg.session.time_in_force, self.limits_hash)
            except PlanError as exc:
                blocking.append("plan")
                checks.append(Check("plan", False, True, str(exc)))
        else:
            blocking.append("plan")
        if plan is not None:
            plan_hash = plan.plan_hash
            record = self._append(session, "plan", {
                "plan": plan.body(), "plan_hash": plan_hash,
                "client_order_ids": plan.client_order_ids()})
            plan_seq = record["seq"]
            session.orders_planned = len(plan.orders)
            prices = {s: q.price for s, q in quotes.items()}
            report = check_plan(plan.orders, account, positions, prices, self.limits)  # type: ignore[arg-type]
            for breach in report.breaches:
                self._append(session, "limit_breach", breach.to_data())
            if not report.passed:
                blocking.append("rules")
        clean = not blocking and plan is not None and report is not None and report.passed
        checked_at = self.clock.now()
        self._append(session, "dry_run_result", {
            "clean": clean, "plan_hash": plan.plan_hash if plan else None, "blocking": blocking,
            "plan_seq": plan_seq, "checked_at": checked_at})
        checked = None
        if plan is not None and plan_seq is not None:
            checked = CheckedPlan(plan, plan.plan_hash, clean, plan_seq, checked_at,
                                  session.session_id)
        return DryRunResult(clean, checks, blocking, plan, report, checked, False, cert)

    def _snapshot(self, session: Session, phase: str, account: AccountSnapshot,
                  positions: Mapping[str, Position], peak: Decimal) -> None:
        self._append(session, "account_snapshot", {
            "phase": phase,
            "equity": account.equity,
            "cash": account.cash,
            "last_close_equity": account.last_close_equity,
            "positions": {s: {"qty": p.qty, "price": p.price} for s, p in sorted(positions.items())},
            "peak_equity": peak,
        })

    # ------------------------------------------------------------------ submit

    def submit(self, session: Session, checked: CheckedPlan) -> SubmitResult:
        """Submit a checked plan. This is the only caller of ``broker.submit_order``.

        It does not trust the caller or the session object: the session must be
        the one that this runner holds the session lock for, its journaled mode
        must be paper, and the dry run result, the plan and the check time are
        read from the journal.
        """
        if not isinstance(checked, CheckedPlan):
            raise SubmissionRefused("plan_not_checked", "submit needs a CheckedPlan")
        if self._active_session_id is None or session.session_id != self._active_session_id:
            raise SubmissionRefused("no_active_session",
                                    "the session is not the session this runner holds the lock for")
        if checked.session_id != session.session_id:
            raise SubmissionRefused("plan_other_session", "the plan belongs to another session")
        records = [r for r in self.journal.records() if r.get("session_id") == session.session_id]
        starts = [r["data"] for r in records if r.get("type") == "session_start"]
        if len(starts) != 1:
            raise SubmissionRefused("no_active_session", "the session has no single session_start record")
        if starts[0].get("mode") != Mode.PAPER.value or session.mode != Mode.PAPER:
            raise SubmissionRefused("not_paper_session",
                                    f"the journaled session mode is {starts[0].get('mode')}")
        if any(r.get("type") == "session_end" for r in records):
            raise SubmissionRefused("no_active_session", "the session has ended")
        results = [r["data"] for r in records if r.get("type") == "dry_run_result"]
        if not results:
            raise SubmissionRefused("no_dry_run", "the journal has no dry run result for this session")
        dry = results[-1]
        if dry.get("plan_hash") != checked.plan_hash or dry.get("plan_seq") != checked.plan_seq:
            raise SubmissionRefused("plan_changed", "the plan is not the plan of the dry run result")
        if dry.get("clean") is not True or dry.get("blocking") or not checked.clean:
            raise SubmissionRefused("plan_not_clean", "the dry run was not clean")
        try:
            checked_at = parse_ts(dry.get("checked_at"))
        except (TypeError, ValueError) as exc:
            raise SubmissionRefused("plan_changed", "the dry run result has no check time") from exc
        deadline = checked_at + timedelta(seconds=self.config.session.max_plan_age_seconds)
        age = self.clock.now() - checked_at
        if self.clock.now() > deadline:
            raise PlanStale(f"the plan is {age.total_seconds():.0f} s old")
        record = next((r for r in records if r.get("seq") == checked.plan_seq), None)
        if record is None or record.get("type") != "plan":
            raise SubmissionRefused("plan_changed", "the plan record is not in the journal")
        data = record["data"]
        if (data.get("plan_hash") != checked.plan_hash
                or hash_canonical(data.get("plan")) != checked.plan_hash
                or checked.plan.plan_hash != checked.plan_hash):
            raise SubmissionRefused("plan_changed", "the plan does not match the journaled plan")

        # The checked-plan gate is passed.
        plan = checked.plan
        session.submitted_plan = plan
        self._append(session, "submission_start",
                     {"plan_hash": checked.plan_hash, "plan_seq": checked.plan_seq})
        session.submission_started = True
        result = SubmitResult()
        halts = {"killed": ("kill_switch_engaged", "the kill switch was engaged before"),
                 "stale": ("plan_stale", "the plan became stale before"),
                 "rejected": ("order_rejected", "the broker rejected")}
        for order in plan.orders:
            request = OrderRequest(
                client_order_id=plan.client_order_id(order), symbol=order.symbol,
                side=order.side, qty=order.qty, order_type=order.order_type,
                time_in_force=order.time_in_force, limit_price=order.limit_price)
            attempt = _Attempt()
            while True:
                status = self._submit_one(session, request, deadline, attempt)
                if status != "send":
                    break
                # The one broker submission call of the package.
                try:
                    accepted = self.broker.submit_order(request)
                except BrokerUnavailable as exc:
                    self._count_error(attempt, exc)
                    continue
                except BrokerRejected as exc:
                    self._order_record(session, request, "rejected", "rejected", None, detail=str(exc))
                    status = "rejected"
                    break
                self._order_record(session, request, "submitted", accepted.status,
                                   accepted.broker_order_id)
                status = "submitted"
                break
            if status in halts:
                reason, text = halts[status]
                self._halt(session, reason, f"{text} {request.client_order_id}")
                result.halt_reason = reason
                break
            result.handled.append(request.client_order_id)
            if request.client_order_id not in session.handled:
                session.handled.append(request.client_order_id)
        return result

    def _order_record(self, session: Session, request: OrderRequest, event: str, status: str,
                      broker_order_id: str | None, **extra: Any) -> None:
        self._append(session, "order", {
            "client_order_id": request.client_order_id, "event": event, "status": status,
            "broker_order_id": broker_order_id, "symbol": request.symbol, "side": request.side,
            "qty": request.qty, "order_type": request.order_type,
            "time_in_force": request.time_in_force, "limit_price": request.limit_price, **extra})

    def _count_error(self, attempt: "_Attempt", exc: Exception) -> None:
        attempt.errors += 1
        if attempt.errors >= self.config.broker.max_consecutive_errors:
            raise BrokerErrorsExceeded(f"{attempt.errors} broker errors in a row: {exc}") from exc
        self.clock.sleep(float(self.config.broker.retry_delay_seconds))

    def _submit_one(self, session: Session, request: OrderRequest, deadline: datetime,
                    attempt: "_Attempt") -> str:
        """The checks before one submission attempt. ``submit`` is its only caller.

        Return ``exists`` (the broker has the client_order_id: never send it
        again), ``killed``, ``stale`` or ``send``. ``submit`` makes the broker
        call only on ``send``, so the kill switch, the plan age and the
        duplicate id are checked immediately before every attempt, retries too.
        """
        while True:
            try:
                existing = self.broker.get_order_by_client_id(request.client_order_id)
            except BrokerUnavailable as exc:
                self._count_error(attempt, exc)
                continue
            if existing is not None:
                self._order_record(session, request, "exists", existing.status,
                                   existing.broker_order_id)
                return "exists"
            if is_engaged(self.state.kill_path):
                return "killed"
            if self.clock.now() > deadline:
                return "stale"
            return "send"

    # ------------------------------------------------------------------ after submit

    def _journaled_order_state(
            self, session: Session) -> tuple[set[str], dict[str, Decimal], dict[str, Decimal]]:
        """For this session: client order ids with a ``final`` order record, and
        the filled quantity and value journaled per client order id."""
        finals: set[str] = set()
        filled: dict[str, Decimal] = {}
        values: dict[str, Decimal] = {}
        for record in self.journal.records():
            if record.get("session_id") != session.session_id:
                continue
            data = record.get("data") or {}
            if record.get("type") == "order" and data.get("event") == "final":
                finals.add(data["client_order_id"])
            elif record.get("type") == "fill":
                cid = data["client_order_id"]
                filled[cid] = filled.get(cid, ZERO) + Decimal(data["qty"])
                values[cid] = values.get(cid, ZERO) + fill_value(data)
        return finals, filled, values

    def _await_final(self, session: Session, plan: Plan, handled: list[str]) -> None:
        """Step 15: wait until every order is final or the timeout ends.

        Safe to call more than once. Every handled order is queried again, also
        one with a ``final`` record: a final record does not mean that its fills
        are complete. A fill is journaled for the quantity and the value that
        the journal does not hold yet, and always before the final record. An
        order gets at most one final record. A filled quantity that the journal
        does not hold yet, with no broker average price, is not settled: the
        order stays pending, and at the timeout it gets no fill record, no
        final record and a halt.
        """
        finals, filled, values = self._journaled_order_state(session)
        timeout = timedelta(seconds=float(self.config.broker.order_timeout_seconds))
        delay = float(self.config.broker.retry_delay_seconds)
        deadline = self.clock.now() + timeout
        latest: dict[str, BrokerOrder | None] = {}
        pending = list(handled)
        to_journal = list(pending)
        while True:
            still: list[str] = []
            for cid in pending:
                order = self._call(lambda cid=cid: self.broker.get_order_by_client_id(cid))
                latest[cid] = order
                if order is None or not order.is_final or self._price_missing(order, filled):
                    still.append(cid)
            pending = still
            if not pending or self.clock.now() >= deadline:
                break
            self.clock.sleep(delay)

        for cid in to_journal:
            order = latest.get(cid)
            if order is None:
                continue
            if self._price_missing(order, filled):
                # Never journal a fill at 0 USD. Without a fill record and a
                # final record, reconciliation finds the difference.
                self._halt(session, "order_not_final",
                           f"{cid} filled {order.filled_qty} with no average fill price")
                continue
            # The value of the whole fill at the broker, minus the value journaled.
            total_value = order.filled_qty * (order.filled_avg_price or ZERO)  # price known here
            new_qty = order.filled_qty - filled.get(cid, ZERO)
            new_value = total_value - values.get(cid, ZERO)
            if new_qty > ZERO:
                self._append(session, "fill", {
                    "client_order_id": cid, "symbol": order.symbol, "side": order.side,
                    "qty": new_qty, "price": new_value / new_qty, "value": new_value})
            if not order.is_final or cid in finals:
                continue
            self._append(session, "order", {"event": "final", **order.to_data()})
            if order.filled_qty != order.qty:
                self._halt(session, "order_underfilled",
                           f"{cid} filled {order.filled_qty} of {order.qty} ({order.status})")
        session.orders_filled = self._count_filled(session)

    @staticmethod
    def _price_missing(order: BrokerOrder, filled: Mapping[str, Decimal]) -> bool:
        """A filled quantity that the journal does not hold, with no average price."""
        new_qty = order.filled_qty - filled.get(order.client_order_id, ZERO)
        return new_qty > ZERO and order.filled_avg_price is None

    def _count_filled(self, session: Session) -> int:
        """Orders with a final record and a full fill, counted from the journal."""
        count = 0
        for record in self.journal.records():
            data = record.get("data") or {}
            if (record.get("session_id") == session.session_id and record.get("type") == "order"
                    and data.get("event") == "final"
                    and Decimal(data["filled_qty"]) == Decimal(data["qty"])):
                count += 1
        return count

    def _post_session(self, session: Session) -> None:
        """Step 16: post-session snapshot, reconciliation and account checks."""
        account = self._call(self.broker.get_account)
        positions = self._call(self.broker.get_positions)
        broker_orders = self._call(lambda: self.broker.list_orders(since=session.started_at))
        peak = account.equity if session.peak_equity is None else max(session.peak_equity, account.equity)
        session.peak_equity = peak
        self._snapshot(session, "post_session", account, positions, peak)

        records = [r for r in self.journal.records() if r.get("session_id") == session.session_id]
        pre = next((r["data"] for r in records if r["type"] == "account_snapshot"
                    and r["data"].get("phase") == "pre_session"), None)
        if pre is None:
            raise RuntimeError("no pre_session account snapshot in the journal")
        orders: dict[str, JournaledOrder] = {}
        fills: list[JournaledFill] = []
        for r in records:
            d = r["data"]
            if r["type"] == "order" and d.get("event") in ("submitted", "exists"):
                orders[d["client_order_id"]] = JournaledOrder(
                    d["client_order_id"], d["symbol"], d["side"], Decimal(d["qty"]))
            elif r["type"] == "fill":
                fills.append(JournaledFill(d["client_order_id"], d["symbol"], d["side"],
                                           Decimal(d["qty"]), Decimal(d["price"]),
                                           fill_value(d)))
        result = reconcile(
            pre_cash=Decimal(pre["cash"]),
            pre_positions={s: Decimal(p["qty"]) for s, p in pre["positions"].items()},
            orders=list(orders.values()), fills=fills, broker_orders=broker_orders,
            broker_positions=positions, broker_cash=account.cash,
            cash_tolerance=self.config.reconciliation.cash_tolerance)
        self._append(session, "reconciliation", result.to_data())
        if not result.matched:
            kinds = sorted({d["kind"] for d in result.differences})
            detail = f"{len(result.differences)} difference(s): {', '.join(kinds)}"
            self._engage(session, "reconciliation_mismatch", detail)
            self._halt(session, "reconciliation_mismatch", detail)

        report = check_account(account, peak, self.limits)
        if not report.passed:
            for breach in report.breaches:
                self._append(session, "limit_breach", breach.to_data())
            rules = {b.rule for b in report.breaches}
            trigger = "daily_loss_limit" if "A1" in rules else "max_drawdown"
            detail = "; ".join(f"{b.limit} observed={b.observed} allowed={b.allowed}"
                               for b in report.breaches)
            self._engage(session, trigger, detail)
            self._halt(session, trigger, detail)
