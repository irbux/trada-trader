"""Session runner: dry run, paper session, halts, kill switch triggers."""

from __future__ import annotations

import dataclasses
import json
from decimal import Decimal

import pytest

from trada.broker.base import ReadOnlyBroker, SubmissionForbidden
from trada.canonical import canonical_dumps, hash_canonical
from trada.journal import verify
from trada.models import Mode, OrderRequest
from trada.session import PlanStale, SubmissionRefused
from trada.state import StateLocked

from tests.support.brokers import FaultInjectingBroker, HookBroker
from tests.support.builders import NOW, D, make_env


def halts(env):
    return [r["data"]["reason"] for r in env.records("halt")]


def kill_triggers(env):
    return [r["data"]["trigger"] for r in env.records("kill_switch")]


def test_clean_paper_session(tmp_path):
    env = make_env(tmp_path)
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "CLEAN" and result.exit_code == 0
    assert result.session_id == "2026-12-07-paper-01"
    assert env.sim.sim_order_count() == 3
    assert not env.kill_engaged
    recon = env.records("reconciliation")[0]["data"]
    assert recon == {"matched": True, "differences": []}
    assert verify(env.state.journal_dir).ok
    types = [r["type"] for r in env.records()]
    assert types[0] == "session_start" and types[-1] == "session_end"
    for needed in ("preflight", "certificate_check", "inputs", "base_weights", "overlay",
                   "account_snapshot", "plan", "dry_run_result", "submission_start", "order", "fill"):
        assert needed in types
    end = env.records("session_end")[0]["data"]
    assert end == {"outcome": "CLEAN", "exploratory": True, "orders_planned": 3, "orders_filled": 3}
    start = env.records("session_start")[0]["data"]
    assert start["broker_kind"] == "simulated" and start["clock"] == "fixed"
    assert start["config_hash"] == env.config.config_hash
    assert start["limits_hash"] == env.limits_hash


def test_every_trada_0003_session_is_exploratory(tmp_path):
    env = make_env(tmp_path)
    env.runner().run(Mode.PAPER)
    cert = env.records("certificate_check")[0]["data"]
    assert cert["status"] == "missing" and cert["exploratory"] is True


def test_dry_run_submits_nothing(tmp_path):
    env = make_env(tmp_path)
    result = env.runner().run(Mode.DRY_RUN)
    assert result.outcome == "DRY_RUN_CLEAN" and result.exit_code == 0
    assert result.session_id == "2026-12-07-dry-run-01"
    assert env.sim.sim_order_count() == 0
    assert env.records("submission_start") == []
    assert env.records("dry_run_result")[0]["data"]["clean"] is True


def test_read_only_broker_refuses_submission(tmp_path):
    env = make_env(tmp_path)
    with pytest.raises(SubmissionForbidden):
        ReadOnlyBroker(env.sim).submit_order(
            OrderRequest("td-x", "AAA", "buy", D(1), "market", "day"))
    assert env.sim.sim_order_count() == 0


def test_dry_run_and_paper_give_the_same_plan_hash(tmp_path):
    env = make_env(tmp_path)
    env.runner().run(Mode.DRY_RUN)
    env.runner().run(Mode.PAPER)
    hashes = [r["data"]["plan_hash"] for r in env.records("plan")]
    assert len(hashes) == 2 and hashes[0] == hashes[1]


def test_plan_with_one_breach_is_rejected_whole(tmp_path):
    # AAA and CCC pass; BBB is 623 x 48.10 = 29966.30 > 25000.
    env = make_env(tmp_path, weights={"AAA": "0.10", "BBB": "0.30", "CCC": "0.05"})
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    plan = env.records("plan")[0]["data"]["plan"]
    assert len(plan["orders"]) == 3
    breaches = env.records("limit_breach")
    assert [(b["data"]["limit"], b["data"]["symbol"]) for b in breaches] == [("max_order_notional", "BBB")]
    assert halts(env) == ["plan_rejected"]
    assert env.sim.sim_order_count() == 0
    assert env.records("submission_start") == []
    assert not env.kill_engaged


def test_dry_run_with_a_breach_is_blocked(tmp_path):
    env = make_env(tmp_path, weights={"AAA": "0.10", "BBB": "0.30", "CCC": "0.05"})
    result = env.runner().run(Mode.DRY_RUN)
    assert result.outcome == "DRY_RUN_BLOCKED" and result.exit_code == 3
    assert "rules" in env.records("dry_run_result")[0]["data"]["blocking"]


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.DRY_RUN])
def test_daily_loss_breach_engages_the_kill_switch(tmp_path, mode):
    env = make_env(tmp_path)
    env.sim.sim_adjust_cash(Decimal("-4000"))  # 4 % below the last close
    result = env.runner().run(mode)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.kill_engaged
    assert kill_triggers(env) == ["daily_loss_limit"]
    assert halts(env) == ["daily_loss_limit"]
    assert env.records("limit_breach")[0]["data"]["limit"] == "daily_loss_limit"
    assert env.sim.sim_order_count() == 0
    assert env.records("plan") == []


@pytest.mark.parametrize("mode", [Mode.PAPER, Mode.DRY_RUN])
def test_drawdown_breach_engages_the_kill_switch(tmp_path, mode):
    env = make_env(tmp_path)
    assert env.runner().run(Mode.DRY_RUN).outcome == "DRY_RUN_CLEAN"  # peak 100000 in the journal
    env.sim.sim_adjust_cash(Decimal("-16000"))
    env.sim.sim_roll_day()  # no daily loss, only the drawdown
    result = env.runner().run(mode)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.kill_engaged
    assert kill_triggers(env) == ["max_drawdown"]
    assert halts(env) == ["max_drawdown"]
    snapshot = env.records("account_snapshot")[-1]["data"]
    assert snapshot["peak_equity"] == "100000.00"
    assert env.sim.sim_order_count() == 0


def _mismatch(kind):
    def hook(n, order, sim):
        if n != 3:
            return
        if kind == "cash":
            sim.sim_adjust_cash(Decimal("-5"))
        elif kind == "position":
            sim.sim_adjust_position("AAA", Decimal("1"))
        elif kind == "outside_order":
            sim.sim_inject_order("CCC", "buy", Decimal("1"))
    return hook


@pytest.mark.parametrize("kind,expected", [
    ("cash", "cash"), ("position", "position"), ("outside_order", "unexpected_order")])
def test_reconciliation_mismatch_halts(tmp_path, kind, expected):
    env = make_env(tmp_path)
    hook = _mismatch(kind)
    broker = HookBroker(env.sim, after_submit=lambda n, o: hook(n, o, env.sim))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    recon = env.records("reconciliation")[0]["data"]
    assert recon["matched"] is False
    assert expected in {d["kind"] for d in recon["differences"]}
    assert env.kill_engaged
    assert "reconciliation_mismatch" in kill_triggers(env)
    assert "reconciliation_mismatch" in halts(env)
    assert any(kind == "halt" for kind, _ in env.alerts.sent)
    assert any(kind == "kill_switch" for kind, _ in env.alerts.sent)


def test_order_not_final_is_a_reconciliation_mismatch(tmp_path):
    env = make_env(tmp_path)
    env.sim.sim_set_fill_fraction(Decimal("0.5"), final=False)
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED"
    recon = env.records("reconciliation")[0]["data"]
    assert recon["matched"] is False
    assert {d["kind"] for d in recon["differences"]} == {"order_not_final"}
    assert env.kill_engaged and "reconciliation_mismatch" in halts(env)


def test_under_fill_halts(tmp_path):
    env = make_env(tmp_path)
    env.sim.sim_set_fill_fraction(Decimal("0.5"), final=True)
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert halts(env).count("order_underfilled") == 3
    assert env.records("reconciliation")[0]["data"]["matched"] is True
    assert not env.kill_engaged


def test_rejected_order_stops_the_submission(tmp_path):
    env = make_env(tmp_path)
    broker = HookBroker(env.sim, reject_symbols=["BBB"])
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert halts(env) == ["order_rejected"]
    events = [(r["data"]["client_order_id"][12:15], r["data"]["event"]) for r in env.records("order")]
    assert ("BBB", "rejected") in events
    assert not any(sym == "CCC" for sym, _ in events)
    assert env.sim.sim_order_count() == 1
    assert env.records("reconciliation")[0]["data"]["matched"] is True


def test_three_broker_errors_in_a_row_engage_the_kill_switch(tmp_path):
    env = make_env(tmp_path)
    broker = FaultInjectingBroker(env.sim, fail_before={"submit_order": 3})
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.kill_engaged
    assert kill_triggers(env) == ["broker_errors"]
    assert halts(env) == ["broker_errors"]
    assert env.sim.sim_order_count() == 0


def test_two_broker_errors_are_retried(tmp_path):
    env = make_env(tmp_path)
    broker = FaultInjectingBroker(env.sim, fail_before={"submit_order": 2, "get_account": 2})
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "CLEAN"
    assert env.sim.sim_order_count() == 3


def test_preflight_broker_errors_engage_the_kill_switch(tmp_path):
    env = make_env(tmp_path)
    broker = FaultInjectingBroker(env.sim, fail_before={"get_clock": 3})
    result = env.runner(broker).run(Mode.DRY_RUN)
    assert result.outcome == "HALTED"
    assert kill_triggers(env) == ["broker_errors"]


def test_interrupted_session_engages_the_kill_switch_on_the_next_run(tmp_path):
    env = make_env(tmp_path)

    def interrupt(n, order):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        env.runner(HookBroker(env.sim, after_submit=interrupt)).run(Mode.PAPER)
    assert env.records("session_end") == []
    assert not env.kill_engaged

    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.kill_engaged
    assert kill_triggers(env) == ["interrupted_session"]
    halt = env.records("halt")[0]["data"]
    assert halt["reason"] == "interrupted_session"
    assert halt["recovered_session_id"] == "2026-12-07-paper-01"
    recovered = [r["data"] for r in env.records("order") if r["data"]["event"] == "recovered"]
    assert len(recovered) == 3
    assert sum(1 for r in recovered if r["status"] == "filled") == 1
    assert env.sim.sim_order_count() == 1

    # After a release the interrupted session is ignored, and the date is done.
    env.state.kill_path.unlink()
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "ALREADY_DONE" and result.exit_code == 3
    assert env.sim.sim_order_count() == 1


def test_kill_between_two_orders_stops_the_second(tmp_path):
    env = make_env(tmp_path)

    def kill_after_first(n, order):
        if n == 1:
            env.state.kill_path.write_text("operator kill")

    result = env.runner(HookBroker(env.sim, after_submit=kill_after_first)).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert env.sim.sim_order_count() == 1
    assert "kill_switch_engaged" in halts(env)


def test_internal_error_after_submission_engages_the_kill_switch(tmp_path):
    env = make_env(tmp_path)

    def boom(n, order):
        raise RuntimeError("surprise")

    result = env.runner(HookBroker(env.sim, after_submit=boom)).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 1
    assert halts(env) == ["internal_error"]
    assert kill_triggers(env) == ["internal_error"]
    assert env.records("session_end")[0]["data"]["outcome"] == "HALTED"


def test_internal_error_before_submission_does_not_engage(tmp_path):
    env = make_env(tmp_path)

    class Boom(HookBroker):
        def get_positions(self):
            raise RuntimeError("surprise")

    result = env.runner(Boom(env.sim)).run(Mode.PAPER)
    assert result.exit_code == 1 and halts(env) == ["internal_error"]
    assert not env.kill_engaged


def test_stale_prices_block_the_dry_run(tmp_path):
    env = make_env(tmp_path)
    env.clock.advance(3600)
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert halts(env) == ["preflight_failed"]
    preflight = {c["name"]: c for c in env.records("preflight")[0]["data"]["checks"]}
    assert preflight["inputs"]["ok"] is False
    assert env.sim.sim_order_count() == 0


def test_future_prices_block_the_dry_run(tmp_path):
    env = make_env(tmp_path)
    env.clock.advance(-600)
    assert env.runner().run(Mode.DRY_RUN).outcome == "DRY_RUN_BLOCKED"


def test_outside_the_window_blocks(tmp_path):
    env = make_env(tmp_path)
    env.clock.advance(-3 * 3600)  # 06:40 in New York
    result = env.runner().run(Mode.DRY_RUN)
    assert result.outcome == "DRY_RUN_BLOCKED"
    preflight = {c["name"]: c for c in env.records("preflight")[0]["data"]["checks"]}
    assert preflight["calendar"]["ok"] is False


def test_demo_certificate_blocks(tmp_path):
    env = make_env(tmp_path)
    doc = {"result": "pass", "demo": True, "created_at": "2026-12-01T00:00:00Z", "identity": {}}
    doc["content_hash"] = hash_canonical(doc)
    (env.state.path / "certificate.json").write_text(canonical_dumps(doc))
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert env.records("certificate_check")[0]["data"]["status"] == "demo"
    assert env.sim.sim_order_count() == 0


def test_empty_plan_ends_no_change(tmp_path):
    env = make_env(tmp_path, weights={})
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "NO_CHANGE" and result.exit_code == 0
    assert env.records("submission_start") == []
    assert env.records("reconciliation")[0]["data"]["matched"] is True


def test_held_lock_refuses_a_second_session(tmp_path):
    env = make_env(tmp_path)
    with env.state.session_lock():
        with pytest.raises(StateLocked):
            env.runner().run(Mode.PAPER)
    assert env.records() == []


def test_invalid_journal_engages_the_kill_switch_and_appends_nothing(tmp_path):
    env = make_env(tmp_path)
    env.runner().run(Mode.DRY_RUN)
    (env.state.journal_dir / "junk.txt").write_text("x")
    before = env.records()
    result = env.runner().run(Mode.PAPER)
    assert result.exit_code == 5 and result.session_id is None
    assert env.kill_engaged
    assert json.loads(env.state.kill_path.read_text())["trigger"] == "journal_invalid"
    assert env.records() == before


# ----- submit() only takes the plan that the dry run checked -----

def _checked(env):
    runner = env.runner()
    ctx = runner.open_session(Mode.PAPER)
    session = ctx.__enter__()
    dry = runner.dry_run(session)
    return runner, ctx, session, dry


def test_submit_refuses_a_changed_plan(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, session, dry = _checked(env)
    try:
        assert dry.clean
        other = dataclasses.replace(dry.checked.plan, orders=dry.checked.plan.orders[:1])
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, dataclasses.replace(dry.checked, plan=other))
        assert info.value.reason == "plan_changed"
        with pytest.raises(SubmissionRefused):
            runner.submit(session, dataclasses.replace(dry.checked, plan_hash="sha256:" + "0" * 64))
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_submit_refuses_a_plan_that_is_not_clean(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, session, dry = _checked(env)
    try:
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, dataclasses.replace(dry.checked, clean=False))
        assert info.value.reason == "plan_not_clean"
        with pytest.raises(SubmissionRefused):
            runner.submit(session, dry.plan)  # a bare Plan is not a CheckedPlan
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_submit_refuses_a_stale_plan(tmp_path):
    env = make_env(tmp_path)
    runner, ctx, session, dry = _checked(env)
    try:
        env.clock.advance(121)
        with pytest.raises(PlanStale):
            runner.submit(session, dry.checked)
    finally:
        ctx.__exit__(None, None, None)
    assert env.sim.sim_order_count() == 0


def test_stale_plan_halts_the_session(tmp_path):
    env = make_env(tmp_path)

    runner = env.runner()
    original = runner.dry_run

    def slow_dry_run(session, already_done=None):
        result = original(session, already_done)
        env.clock.advance(121)
        return result

    runner.dry_run = slow_dry_run
    result = runner.run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert halts(env) == ["plan_stale"]
    assert env.sim.sim_order_count() == 0


@pytest.mark.parametrize("cash", ["-100000", "-100500"])  # equity 0 and equity -500
def test_non_positive_equity_and_peak_halt_before_any_plan(tmp_path, cash):
    # A fresh journal: the peak is the current equity, so it is 0 or less (A2).
    # The account check halts before the plan, so R5 positive_equity is never reached.
    env = make_env(tmp_path)
    env.sim.sim_adjust_cash(Decimal(cash))
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    breaches = [(r["data"]["limit"], r["data"]["observed"]) for r in env.records("limit_breach")]
    assert ("max_drawdown_from_peak", None) in breaches
    assert env.kill_engaged
    assert env.records("plan") == [] and env.records("submission_start") == []
    assert env.sim.sim_order_count() == 0
