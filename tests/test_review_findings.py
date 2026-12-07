"""Regression tests for the 12 review findings on trada-trader PR #5 (commit 68e30ec).

Each test name starts with the finding number (f01 to f11). Finding 12 is in
``test_journal.py``.
"""

from __future__ import annotations

import dataclasses
import fcntl
import json
import os
import pathlib
import threading
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from trada.broker.base import BrokerUnavailable
from trada.broker.simulated import SimulatedBroker
from trada.canonical import canonical_dumps, hash_canonical
from trada.certificate import CertificateContext, basic_certificate_check
from trada.cli import main
from trada.clock import FixedClock
import trada.journal as journal_module
from trada.journal import Journal, verify
from trada.killswitch import is_engaged, read_content, release
from trada.models import Mode, Outcome
from trada.session import CheckedPlan, PlanStale, SubmissionRefused
from trada.signals import SessionInputsFile, StaticMarketData

from tests.support.brokers import FaultInjectingBroker, HookBroker
from tests.support.builders import BASIC_INPUTS, FIXTURE_CONFIG, NOW, make_env, write_inputs

UTC = timezone.utc


def halts(env):
    return [r["data"]["reason"] for r in env.records("halt")]


# ----- f01: kill switch and plan age are checked inside the retry loop -----

class FailFirstSubmit(FaultInjectingBroker):
    """The first submit_order fails with BrokerUnavailable after running ``action``."""

    def __init__(self, inner, action):
        super().__init__(inner)
        self.action = action
        self.submit_calls = 0

    def submit_order(self, request):
        self.submit_calls += 1
        if self.submit_calls == 1:
            self.action()
            raise BrokerUnavailable("injected")
        return self.inner.submit_order(request)


def test_f01_kill_engaged_mid_retry_stops_the_next_attempt(tmp_path):
    env = make_env(tmp_path)
    broker = FailFirstSubmit(env.sim, lambda: env.state.kill_path.write_text("operator kill"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert broker.submit_calls == 1
    assert env.sim.sim_order_count() == 0
    assert "kill_switch_engaged" in halts(env)


def test_f01_plan_stale_mid_retry_stops_the_next_attempt(tmp_path):
    env = make_env(tmp_path)
    broker = FailFirstSubmit(env.sim, lambda: env.clock.advance(200))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert broker.submit_calls == 1
    assert env.sim.sim_order_count() == 0
    assert "plan_stale" in halts(env)


# ----- f02: submit() verifies the dry run result itself -----

def _open(env, mode=Mode.PAPER, broker=None):
    runner = env.runner(broker)
    ctx = runner.open_session(mode)
    return runner, ctx, ctx.__enter__()


def test_f02_refuses_a_caller_claim_of_clean_when_the_journaled_dry_run_failed(tmp_path):
    env = make_env(tmp_path, weights={"AAA": "0.10", "BBB": "0.30", "CCC": "0.05"})
    runner, ctx, session = _open(env)
    try:
        dry = runner.dry_run(session)
        assert not dry.clean and dry.checked is not None
        forged = dataclasses.replace(dry.checked, clean=True)
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, forged)
        assert info.value.reason == "plan_not_clean"
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_f02_refuses_a_dry_run_only_session(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, session = _open(env, Mode.DRY_RUN)
    try:
        dry = runner.dry_run(session)
        assert dry.clean
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, dry.checked)
        assert info.value.reason == "not_paper_session"
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_f02_staleness_uses_the_journaled_check_time_not_the_caller_claim(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, session = _open(env)
    try:
        dry = runner.dry_run(session)
        env.clock.advance(121)
        fresh_claim = dataclasses.replace(dry.checked, checked_at=env.clock.now())
        with pytest.raises(PlanStale):
            runner.submit(session, fresh_claim)
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_f02_refuses_a_session_without_a_dry_run_result(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, other = _open(env, Mode.DRY_RUN)
    try:
        foreign = runner.dry_run(other).checked
    finally:
        ctx.__exit__(None, None, None)
    runner, ctx, session = _open(env)
    try:
        claim = CheckedPlan(foreign.plan, foreign.plan_hash, True, foreign.plan_seq,
                            env.clock.now(), session.session_id)
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, claim)
        assert info.value.reason == "no_dry_run"
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_f02_refuses_a_session_that_has_ended(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, session = _open(env)
    try:
        dry = runner.dry_run(session)
        runner.end_session(session, Outcome.HALTED)
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, dry.checked)
        assert info.value.reason == "no_active_session"
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_f02_refuses_a_plan_from_another_dry_run_result(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, session = _open(env)
    try:
        dry = runner.dry_run(session)
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, dataclasses.replace(dry.checked, plan_seq=dry.checked.plan_seq - 1))
        assert info.value.reason == "plan_changed"
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


# ----- f03: an unreadable journal file -----

@pytest.fixture
def unreadable_day_files(monkeypatch):
    """Make every journal day file raise PermissionError on read (no permission bits used)."""
    real = pathlib.Path.read_bytes

    def read_bytes(self):
        if self.name.endswith(".jsonl"):
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    def enable():
        monkeypatch.setattr(pathlib.Path, "read_bytes", read_bytes)
    return enable


def _cli(state_dir, *argv):
    return main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir), *argv])


def test_f03_verify_reports_an_unreadable_day_file_as_a_failure(state_dir, unreadable_day_files):
    assert _cli(state_dir, "run", "--dry-run", "--inputs", str(BASIC_INPUTS)) == 0
    unreadable_day_files()
    result = verify(state_dir / "journal")
    assert result.ok is False
    assert result.failure.check == "unreadable"


def test_f03_kill_with_an_unreadable_journal_still_creates_kill(state_dir, unreadable_day_files):
    assert _cli(state_dir, "run", "--dry-run", "--inputs", str(BASIC_INPUTS)) == 0
    unreadable_day_files()
    assert main(["--state-dir", str(state_dir), "kill", "--reason", "journal broken"]) == 0
    assert is_engaged(state_dir / "KILL")


def test_f03_run_with_an_unreadable_journal_engages_kill_and_exits_5(state_dir, unreadable_day_files):
    assert _cli(state_dir, "run", "--dry-run", "--inputs", str(BASIC_INPUTS)) == 0
    unreadable_day_files()
    assert _cli(state_dir, "run", "--mode", "paper", "--inputs", str(BASIC_INPUTS)) == 5
    assert json.loads((state_dir / "KILL").read_text())["trigger"] == "journal_invalid"
    assert not (state_dir / "sim-broker.json").exists()


# ----- f04: interrupted session recovery engages KILL before the lookup -----

def test_f04_recovery_lookup_that_raises_still_leaves_kill_engaged(tmp_path):
    env = make_env(tmp_path)

    def interrupt(n, order):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        env.runner(HookBroker(env.sim, after_submit=interrupt)).run(Mode.PAPER)
    assert not env.kill_engaged

    class LookupFails(HookBroker):
        def get_order_by_client_id(self, cid):
            raise RuntimeError("broker lookup failed")

    result = env.runner(LookupFails(env.sim)).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 1
    assert env.kill_engaged
    triggers = [r["data"]["trigger"] for r in env.records("kill_switch")]
    assert triggers[0] == "interrupted_session"
    assert "internal_error" in halts(env)
    # The interrupted session is not marked recovered: the next run checks it again.
    assert not any(r["data"].get("recovered_session_id") for r in env.records("halt"))


# ----- f05: the live kill switch state is checked before the final outcome -----

def test_f05_kill_during_the_final_order_is_not_clean(tmp_path):
    env = make_env(tmp_path)

    def kill_on_last(n, order):
        if n == 3:
            env.state.kill_path.write_text("operator kill")

    result = env.runner(HookBroker(env.sim, after_submit=kill_on_last)).run(Mode.PAPER)
    assert env.sim.sim_order_count() == 3
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert "kill_switch_engaged" in halts(env)


def test_f05_kill_during_reconciliation_is_not_clean(tmp_path):
    env = make_env(tmp_path)

    class KillDuringReconcile(HookBroker):
        def list_orders(self, *, since, open_only=False):
            if not open_only:  # the reconciliation call, not the preflight call
                env.state.kill_path.write_text("operator kill")
            return super().list_orders(since=since, open_only=open_only)

    result = env.runner(KillDuringReconcile(env.sim)).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert env.records("session_end")[0]["data"]["outcome"] == "HALTED"


# ----- f06: verify reads a consistent snapshot -----

def test_f06_verify_waits_for_a_concurrent_append(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    journal.append("alert", {"kind": "a", "message": "2"})
    day = jdir / "2026-12-07.jsonl"
    head = jdir / "HEAD"
    before_day, before_head = day.read_bytes(), head.read_bytes()
    journal.append("alert", {"kind": "a", "message": "3"})
    after_day, after_head = day.read_bytes(), head.read_bytes()
    day.write_bytes(before_day)
    head.write_bytes(before_head)
    new_line = after_day[len(before_day):]

    # Act as a writer in the middle of the third append, holding the append lock.
    fd = os.open(jdir / ".lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    results = []
    try:
        with open(day, "ab") as handle:
            handle.write(new_line[:20])
        assert not journal_module._verify_snapshot(jdir).ok  # an unlocked read sees the partial state
        thread = threading.Thread(target=lambda: results.append(verify(jdir)))
        thread.start()
        thread.join(0.3)
        assert thread.is_alive() and results == []  # verify waits for the lock
        with open(day, "ab") as handle:
            handle.write(new_line[20:])
        head.write_bytes(after_head)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    thread.join(5)
    assert results and results[0].ok and results[0].warnings == [] and results[0].last_seq == 3


def test_f06_leftover_head_tmp_after_an_interrupted_replace_passes(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    (jdir / "HEAD.tmp").write_text('{"hash":"sha256:x","seq":9')
    result = verify(jdir)
    assert result.ok, result.failure
    journal.append("alert", {"kind": "a", "message": "2"})
    assert verify(jdir).ok


def test_f06_verify_creates_no_file(tmp_path):
    jdir = tmp_path / "journal"
    jdir.mkdir()
    verify(jdir)
    assert list(jdir.iterdir()) == []


# ----- f07: broker state is read only after the session lock is held -----

def test_f07_second_runner_sees_the_first_runner_final_state(tmp_path):
    env = make_env(tmp_path)
    day2 = datetime(2026, 12, 8, 14, 40, tzinfo=UTC)
    inputs2 = write_inputs(tmp_path / "inputs2.json", prices_as_of="2026-12-08T14:38:00Z")
    market2 = StaticMarketData(SessionInputsFile(inputs2))
    clock2 = FixedClock(day2)
    # Both brokers exist before either run starts: the runs overlap.
    sim2 = SimulatedBroker(env.state.sim_broker_path, starting_cash=Decimal("100000.00"),
                           slippage_bps=Decimal(0), market_data=market2, clock=clock2)
    runner1 = env.runner()
    runner2 = env.runner(broker=sim2, inputs_path=inputs2)
    runner2.clock = clock2
    sim2.market_data = runner2.market_data
    env.sim.market_data = runner1.market_data

    assert sim2.get_account().cash == Decimal("100000.00")  # sim2 read the state early
    assert runner1.run(Mode.PAPER).outcome == "CLEAN"
    result = runner2.run(Mode.PAPER)
    assert result.session_id == "2026-12-08-paper-01"
    assert result.outcome == "NO_CHANGE", result.halts  # the positions are already there
    pre = [r["data"] for r in env.records("account_snapshot")
           if r["session_id"] == result.session_id and r["data"]["phase"] == "pre_session"][0]
    assert pre["positions"]["AAA"]["qty"] == "197"
    assert Decimal(pre["cash"]) < Decimal(100000)
    state = json.loads(env.state.sim_broker_path.read_text())
    assert len(state["orders"]) == 3


# ----- f08: kill switch path forms and content reads -----

def test_f08_symlink_to_another_file_is_engaged_and_its_target_is_not_read(tmp_path, state_dir, capsys):
    target = tmp_path / "unrelated.txt"
    target.write_text("unrelated-content-xyz")
    kill = state_dir / "KILL"
    os.symlink(target, kill)
    assert is_engaged(kill)
    assert "unrelated-content-xyz" not in json.dumps(read_content(kill))
    capsys.readouterr()
    assert main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir), "status", "--json"]) == 0
    out = capsys.readouterr().out
    assert json.loads(out)["kill_switch"]["engaged"] is True
    assert "unrelated-content-xyz" not in out
    journal = Journal(state_dir / "journal", FixedClock(NOW))
    assert release(kill, journal=journal, operator="o", reason="r", verify_ok=True).status == "released"
    assert not os.path.lexists(kill)
    assert target.read_text() == "unrelated-content-xyz"
    assert "unrelated-content-xyz" not in (state_dir / "journal" / "2026-12-07.jsonl").read_text()


def test_f08_fifo_is_engaged_and_is_not_read(state_dir, capsys):
    kill = state_dir / "KILL"
    os.mkfifo(kill)
    assert is_engaged(kill)
    results = []
    thread = threading.Thread(target=lambda: results.append(read_content(kill)), daemon=True)
    thread.start()
    thread.join(5)
    assert results, "read_content blocked on a FIFO"
    capsys.readouterr()
    status_thread = threading.Thread(
        target=lambda: results.append(main(["--config", str(FIXTURE_CONFIG), "--state-dir",
                                            str(state_dir), "status"])), daemon=True)
    status_thread.start()
    status_thread.join(10)
    assert len(results) == 2 and results[1] == 0, "status blocked on a FIFO"
    journal = Journal(state_dir / "journal", FixedClock(NOW))
    assert release(kill, journal=journal, operator="o", reason="r", verify_ok=True).status == "released"
    assert not os.path.lexists(kill)


def test_f08_lookup_error_means_engaged(state_dir, monkeypatch):
    def lstat_fails(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "lstat", lstat_fails)
    assert is_engaged(state_dir / "KILL") is True


def test_f08_only_a_confirmed_missing_path_is_released(state_dir):
    assert is_engaged(state_dir / "KILL") is False


# ----- f09: demo = true takes precedence -----

def _demo_cert(path, **broken):
    doc = {"result": "pass", "demo": True, "created_at": "2026-12-01T00:00:00Z", "identity": {}}
    doc["content_hash"] = hash_canonical(doc)
    doc.update(broken)
    for key, value in list(doc.items()):
        if value is None:
            del doc[key]
    path.write_text(canonical_dumps(doc))


@pytest.mark.parametrize("broken", [
    {"created_at": "not-a-date"}, {"identity": None}, {"result": "maybe"},
    {"content_hash": "sha256:" + "0" * 64}])
def test_f09_demo_with_another_malformed_field_is_still_demo(tmp_path, broken):
    path = tmp_path / "certificate.json"
    _demo_cert(path, **broken)
    result = basic_certificate_check(CertificateContext(path, NOW, None, 90))
    assert result.status == "demo" and result.blocks_paper


def test_f09_demo_with_a_malformed_field_blocks_the_session(tmp_path):
    env = make_env(tmp_path)
    _demo_cert(env.state.path / "certificate.json", created_at="not-a-date")
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    checks = {c["name"]: c for c in env.records("preflight")[0]["data"]["checks"]}
    assert checks["certificate"]["ok"] is False and checks["certificate"]["detail"] == "demo"
    assert halts(env) == ["preflight_failed"]
    assert env.sim.sim_order_count() == 0


# ----- f10: an explicit live request always exits 3 first -----

def test_f10_live_with_a_missing_config_file_exits_3(tmp_path, state_dir):
    code = main(["--config", str(tmp_path / "missing.toml"), "--state-dir", str(state_dir),
                 "run", "--mode", "live", "--inputs", str(BASIC_INPUTS)])
    assert code == 3
    assert list(state_dir.iterdir()) == []


def test_f10_live_with_a_missing_inputs_file_exits_3(tmp_path, state_dir):
    code = main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir),
                 "run", "--mode", "live", "--inputs", str(tmp_path / "missing.json")])
    assert code == 3
    assert list(state_dir.iterdir()) == []


def test_f10_live_without_inputs_option_or_config_exits_3(state_dir):
    assert main(["--state-dir", str(state_dir), "run", "--mode", "live"]) == 3
    assert list(state_dir.iterdir()) == []


# ----- f11: the 6 conditions that block live -----

CONDITIONS = ["certificate identity match", "20 clean paper sessions in a row from the same identity",
              "kill switch",
              "owner authorization file", "config plus environment switch", "live credentials"]


def test_f11_status_lists_the_6_live_conditions_in_json_and_text(state_dir, capsys):
    base = ["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir), "status"]
    capsys.readouterr()
    assert main([*base, "--json"]) == 0
    conditions = json.loads(capsys.readouterr().out)["live"]["conditions"]
    assert [c["name"] for c in conditions] == CONDITIONS
    assert [c["state"] for c in conditions[3:]] == ["blocked"] * 3
    assert conditions[1]["state"] == "blocked"  # clean_streak 0 of 20
    assert main(base) == 0
    text = capsys.readouterr().out
    for number, name in enumerate(CONDITIONS, start=1):
        assert f"{number}. {name}:" in text


# ----- SME finding 1: settle the orders after a broker-error halt -----

class FailAfterFirstSubmit(FaultInjectingBroker):
    """The first submit_order succeeds; every later one fails with BrokerUnavailable."""

    def __init__(self, inner, fail_reconcile_listing=False):
        super().__init__(inner)
        self.submits = 0
        self.fail_reconcile_listing = fail_reconcile_listing

    def submit_order(self, request):
        self.submits += 1
        if self.submits > 1:
            raise BrokerUnavailable("injected")
        return self.inner.submit_order(request)

    def list_orders(self, *, since, open_only=False):
        if self.fail_reconcile_listing and not open_only:
            raise BrokerUnavailable("injected listing failure")
        return self.inner.list_orders(since=since, open_only=open_only)


def test_sme1_broker_errors_after_one_fill_still_journal_fill_snapshot_and_reconciliation(tmp_path):
    env = make_env(tmp_path)
    result = env.runner(FailAfterFirstSubmit(env.sim)).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.kill_engaged
    assert [r["data"]["trigger"] for r in env.records("kill_switch")][0] == "broker_errors"
    assert env.sim.sim_order_count() == 1
    fills = [r["data"] for r in env.records("fill")]
    assert [(f["symbol"], f["qty"]) for f in fills] == [("AAA", "197")]
    phases = [r["data"]["phase"] for r in env.records("account_snapshot")]
    assert phases == ["pre_session", "post_session"]
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True
    assert env.kill_engaged  # the kill switch stays engaged after a matched reconciliation


def test_sme1_session_without_reconciliation_is_recovered_on_the_next_run(tmp_path):
    env = make_env(tmp_path)
    broker = FailAfterFirstSubmit(env.sim, fail_reconcile_listing=True)
    first = env.runner(broker).run(Mode.PAPER)
    assert first.outcome == "HALTED"
    assert env.records("reconciliation") == []
    assert env.records("session_end")  # the session ended, but it never reconciled
    env.state.kill_path.unlink()  # an operator release
    second = env.runner().run(Mode.PAPER)
    assert second.outcome == "HALTED"
    assert env.kill_engaged
    halt = env.records("halt")[-1]["data"]
    assert halt["reason"] == "interrupted_session"
    assert halt["recovered_session_id"] == first.session_id
    assert env.sim.sim_order_count() == 1


# ----- SME finding 5: the broker clock is_open flag blocks -----

class ClosedMarket(HookBroker):
    def get_clock(self):
        from trada.models import BrokerClock
        return BrokerClock(self.inner.get_clock().timestamp, False)


@pytest.mark.parametrize("mode,outcome", [(Mode.DRY_RUN, "DRY_RUN_BLOCKED"), (Mode.PAPER, "HALTED")])
def test_sme5_broker_clock_closed_blocks_the_session(tmp_path, mode, outcome):
    env = make_env(tmp_path)
    result = env.runner(ClosedMarket(env.sim)).run(mode)
    assert result.outcome == outcome and result.exit_code == 3
    checks = {c["name"]: c for c in env.records("preflight")[0]["data"]["checks"]}
    assert checks["broker_market_open"]["ok"] is False
    assert checks["calendar"]["ok"] is True  # the weekday and window check still passes
    assert env.sim.sim_order_count() == 0
