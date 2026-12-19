"""Session runner: dry run, paper session, halts, kill switch triggers."""

from __future__ import annotations

import ast
import dataclasses
import json
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Sequence

import pytest

import trada
from trada.broker.base import BrokerUnavailable, ReadOnlyBroker, SubmissionForbidden
from trada.broker.simulated import SimulatedBroker
from trada.canonical import canonical_dumps, hash_canonical
from trada.clock import FixedClock
from trada.journal import verify
from trada.models import Mode, OrderRequest, Outcome, OverlayResult
from trada.session import CheckedPlan, PlanStale, SubmissionRefused
from trada.signals import SessionInputsFile, StaticMarketData
from trada.state import StateLocked

from tests.support.brokers import FailAfterFirstSubmit, FaultInjectingBroker, HookBroker
from tests.support.builders import D, make_env, write_inputs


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


def _mark_down_after_third_fill(env, symbol, price):
    def hook(n, order):
        if n == 3:
            env.sim.sim_set_price(symbol, D(price))
    return HookBroker(env.sim, after_submit=hook)


def test_daily_loss_after_fills_engages_the_kill_switch(tmp_path):
    env = make_env(tmp_path)
    broker = _mark_down_after_third_fill(env, "AAA", "85")
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.sim.sim_order_count() == 3
    assert env.records("reconciliation")[0]["data"] == {"matched": True, "differences": []}
    post = [r["data"] for r in env.records("account_snapshot") if r["data"]["phase"] == "post_session"]
    assert post[0]["equity"] == "96798.75"  # 197 AAA marked from 101.25 to 85
    assert [b["data"]["limit"] for b in env.records("limit_breach")] == ["daily_loss_limit"]
    assert env.kill_engaged
    assert kill_triggers(env) == ["daily_loss_limit"]
    assert halts(env) == ["daily_loss_limit", "kill_switch_engaged"]  # then the end-of-session kill check


def test_drawdown_after_fills_engages_the_kill_switch(tmp_path):
    env = make_env(tmp_path)
    assert env.runner().run(Mode.DRY_RUN).outcome == "DRY_RUN_CLEAN"  # peak 100000 in the journal
    env.sim.sim_adjust_cash(Decimal("-14000"))
    env.sim.sim_roll_day()  # 14 % below the peak, no daily loss before the session
    broker = _mark_down_after_third_fill(env, "AAA", "92")
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.sim.sim_order_count() == 3
    assert env.records("reconciliation")[0]["data"]["matched"] is True
    assert [b["data"]["limit"] for b in env.records("limit_breach")] == ["max_drawdown_from_peak"]
    assert env.kill_engaged
    assert kill_triggers(env) == ["max_drawdown"]
    assert halts(env) == ["max_drawdown", "kill_switch_engaged"]  # then the end-of-session kill check


class FixedOverlay:
    """Multiplier 1 for each symbol, except the symbols in ``values``."""

    mode: str = "fixed"

    def __init__(self, values: Mapping[str, str]) -> None:
        self.values = {s: D(v) for s, v in values.items()}

    def multipliers(self, session_date: date, symbols: Sequence[str],
                    now: datetime) -> Mapping[str, OverlayResult]:
        return {s: OverlayResult(self.values.get(s, Decimal(1)), "run-test", "fixed", None)
                for s in symbols}


def test_overlay_multiplier_1_trades_the_base_plan(tmp_path):
    env = make_env(tmp_path)
    result = env.runner(overlay=FixedOverlay({"BBB": "1"})).run(Mode.PAPER)
    assert result.outcome == "CLEAN"
    assert env.sim.sim_order_count() == 3


@pytest.mark.parametrize("multiplier", ["1.1", "0.9"])
def test_overlay_multiplier_other_than_1_halts_before_submission(tmp_path, multiplier):
    env = make_env(tmp_path)
    result = env.runner(overlay=FixedOverlay({"BBB": multiplier})).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert halts(env) == ["preflight_failed"]
    preflight = {c["name"]: c for c in env.records("preflight")[0]["data"]["checks"]}
    assert preflight["inputs"]["ok"] is False
    assert env.sim.sim_order_count() == 0
    assert env.records("submission_start") == []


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


UTC = timezone.utc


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


def test_kill_engaged_mid_retry_stops_the_next_attempt(tmp_path):
    env = make_env(tmp_path)
    broker = FailFirstSubmit(env.sim, lambda: env.state.kill_path.write_text("operator kill"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert broker.submit_calls == 1
    assert env.sim.sim_order_count() == 0
    assert "kill_switch_engaged" in halts(env)


def test_plan_stale_mid_retry_stops_the_next_attempt(tmp_path):
    env = make_env(tmp_path)
    broker = FailFirstSubmit(env.sim, lambda: env.clock.advance(200))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert broker.submit_calls == 1
    assert env.sim.sim_order_count() == 0
    assert "plan_stale" in halts(env)


def _open(env, mode=Mode.PAPER, broker=None):
    runner = env.runner(broker)
    ctx = runner.open_session(mode)
    return runner, ctx, ctx.__enter__()


def test_refuses_a_caller_claim_of_clean_when_the_journaled_dry_run_failed(tmp_path):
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


def test_refuses_a_dry_run_only_session(tmp_path):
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


def test_staleness_uses_the_journaled_check_time_not_the_caller_claim(tmp_path):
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


def test_refuses_a_session_without_a_dry_run_result(tmp_path):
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


def test_refuses_a_session_that_has_ended(tmp_path):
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


def test_refuses_a_plan_from_another_dry_run_result(tmp_path):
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


def test_kill_during_the_final_order_is_not_clean(tmp_path):
    env = make_env(tmp_path)

    def kill_on_last(n, order):
        if n == 3:
            env.state.kill_path.write_text("operator kill")

    result = env.runner(HookBroker(env.sim, after_submit=kill_on_last)).run(Mode.PAPER)
    assert env.sim.sim_order_count() == 3
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert "kill_switch_engaged" in halts(env)


def test_kill_during_reconciliation_is_not_clean(tmp_path):
    env = make_env(tmp_path)

    class KillDuringReconcile(HookBroker):
        def list_orders(self, *, since, open_only=False):
            if not open_only:  # the reconciliation call, not the preflight call
                env.state.kill_path.write_text("operator kill")
            return super().list_orders(since=since, open_only=open_only)

    result = env.runner(KillDuringReconcile(env.sim)).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert env.records("session_end")[0]["data"]["outcome"] == "HALTED"


def test_second_runner_sees_the_first_runner_final_state(tmp_path):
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


def test_session_without_reconciliation_is_recovered_on_the_next_run(tmp_path):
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


class ClosedMarket(HookBroker):
    def get_clock(self):
        from trada.models import BrokerClock
        return BrokerClock(self.inner.get_clock().timestamp, False)


@pytest.mark.parametrize("mode,outcome", [(Mode.DRY_RUN, "DRY_RUN_BLOCKED"), (Mode.PAPER, "HALTED")])
def test_broker_clock_closed_blocks_the_session(tmp_path, mode, outcome):
    env = make_env(tmp_path)
    result = env.runner(ClosedMarket(env.sim)).run(mode)
    assert result.outcome == outcome and result.exit_code == 3
    checks = {c["name"]: c for c in env.records("preflight")[0]["data"]["checks"]}
    assert checks["broker_market_open"]["ok"] is False
    assert checks["calendar"]["ok"] is True  # the weekday and window check still passes
    assert env.sim.sim_order_count() == 0


PACKAGE_DIR = Path(trada.__file__).resolve().parent


def test_released_context_without_session_end_submits_nothing(tmp_path):
    env = make_env(tmp_path)
    runner = env.runner()
    with runner.open_session(Mode.PAPER) as session:
        dry = runner.dry_run(session)
        assert dry.clean
    assert env.records("session_end") == []
    with pytest.raises(SubmissionRefused) as info:
        runner.submit(session, dry.checked)
    assert info.value.reason == "no_active_session"
    assert env.sim.sim_order_count() == 0


def test_claimed_mode_that_disagrees_with_the_journal_submits_nothing(tmp_path):
    env = make_env(tmp_path)
    runner = env.runner()
    with runner.open_session(Mode.DRY_RUN) as session:
        dry = runner.dry_run(session)
        assert dry.clean
        session.mode = Mode.PAPER  # the object claims paper; the journal says dry-run
        with pytest.raises(SubmissionRefused) as info:
            runner.submit(session, dry.checked)
        assert info.value.reason == "not_paper_session"
    assert env.sim.sim_order_count() == 0


def test_another_runner_cannot_submit_for_a_session_it_does_not_hold(tmp_path):
    env = make_env(tmp_path)
    runner = env.runner()
    other = env.runner()
    with runner.open_session(Mode.PAPER) as session:
        dry = runner.dry_run(session)
        with pytest.raises(SubmissionRefused) as info:
            other.submit(session, dry.checked)
        assert info.value.reason == "no_active_session"
    assert env.sim.sim_order_count() == 0


def _calls(tree, predicate):
    """(function name, line) of each call that matches, with the enclosing function."""
    found = []

    def walk(node, func):
        for child in ast.iter_child_nodes(node):
            name = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else func
            if isinstance(child, ast.Call) and predicate(child):
                found.append((func, child.lineno))
            walk(child, name)

    walk(tree, None)
    return found


def _is_attr_call(name):
    return lambda call: isinstance(call.func, ast.Attribute) and call.func.attr == name


def test_submit_order_is_called_only_in_submit():
    found = []
    for path in sorted(PACKAGE_DIR.rglob("*.py")):
        for func, line in _calls(ast.parse(path.read_text()), _is_attr_call("submit_order")):
            found.append((path.name, func))
    assert found == [("session.py", "submit")]


def test_submit_one_has_one_caller_after_the_checked_plan_gate():
    tree = ast.parse((PACKAGE_DIR / "session.py").read_text())
    callers = _calls(tree, _is_attr_call("_submit_one"))
    assert len(callers) == 1 and callers[0][0] == "submit"

    def is_gate(call):
        return (_is_attr_call("_append")(call) and len(call.args) >= 2
                and isinstance(call.args[1], ast.Constant) and call.args[1].value == "submission_start")

    gate = _calls(tree, is_gate)
    assert len(gate) == 1 and gate[0][0] == "submit"
    submit_call = _calls(tree, _is_attr_call("submit_order"))
    assert gate[0][1] < callers[0][1] < submit_call[0][1]
