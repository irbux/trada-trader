"""Double-run idempotency and client_order_id."""

from __future__ import annotations

from decimal import Decimal

import pytest

from trada.broker.base import DuplicateClientOrderId
from trada.models import Mode, OrderRequest

from tests.support.brokers import FaultInjectingBroker
from tests.support.builders import make_env


def test_same_paper_session_twice_submits_once(tmp_path):
    env = make_env(tmp_path)
    first = env.runner().run(Mode.PAPER)
    assert first.outcome == "CLEAN"
    count = env.sim.sim_order_count()
    second = env.runner().run(Mode.PAPER)
    assert second.outcome == "ALREADY_DONE" and second.exit_code == 0
    assert second.session_id == "2026-12-07-paper-02"
    assert env.sim.sim_order_count() == count == 3
    assert len(env.records("submission_start")) == 1


def test_already_done_after_a_halted_session_exits_3(tmp_path):
    env = make_env(tmp_path)
    env.sim.sim_set_fill_fraction(Decimal("0.5"), final=True)
    assert env.runner().run(Mode.PAPER).outcome == "HALTED"
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "ALREADY_DONE" and result.exit_code == 3


def test_a_dry_run_after_a_done_session_is_blocked(tmp_path):
    env = make_env(tmp_path)
    env.runner().run(Mode.PAPER)
    result = env.runner().run(Mode.DRY_RUN)
    assert result.outcome == "DRY_RUN_BLOCKED"
    assert "already_done" in env.records("dry_run_result")[-1]["data"]["blocking"]


def test_plan_rejected_session_can_run_again(tmp_path):
    env = make_env(tmp_path, weights={"AAA": "0.10", "BBB": "0.30", "CCC": "0.05"})
    assert env.runner().run(Mode.PAPER).outcome == "HALTED"
    env.inputs_path.write_text(env.inputs_path.read_text().replace('"0.30"', '"0.20"'))
    assert env.runner().run(Mode.PAPER).outcome == "CLEAN"


def test_submit_twice_with_one_plan_submits_each_order_once(tmp_path):
    env = make_env(tmp_path)
    runner = env.runner()
    with runner.open_session(Mode.PAPER) as session:
        dry = runner.dry_run(session)
        first = runner.submit(session, dry.checked)
        second = runner.submit(session, dry.checked)
    assert first.handled == second.handled and len(first.handled) == 3
    assert env.sim.sim_order_count() == 3
    events = [r["data"]["event"] for r in env.records("order")]
    assert events == ["submitted"] * 3 + ["exists"] * 3


def test_lost_response_gives_no_second_order(tmp_path):
    env = make_env(tmp_path)
    broker = FaultInjectingBroker(env.sim, lost_response={"submit_order": 1})
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "CLEAN"
    assert env.sim.sim_order_count() == 3
    events = [r["data"]["event"] for r in env.records("order") if r["data"]["event"] != "final"]
    assert events == ["exists", "submitted", "submitted"]


def test_simulated_broker_refuses_a_duplicate_id(tmp_path):
    env = make_env(tmp_path)
    request = OrderRequest("td-20261207-AAA-0123456789abcdef", "AAA", "buy", Decimal(1), "market", "day")
    env.sim.submit_order(request)
    with pytest.raises(DuplicateClientOrderId):
        env.sim.submit_order(request)
    assert env.sim.sim_order_count() == 1


def test_client_order_id_is_stable_for_equal_inputs(tmp_path):
    a = make_env(tmp_path / "a")
    b = make_env(tmp_path / "b")
    a.runner().run(Mode.DRY_RUN)
    b.runner().run(Mode.DRY_RUN)
    ids_a = a.records("plan")[0]["data"]["client_order_ids"]
    ids_b = b.records("plan")[0]["data"]["client_order_ids"]
    assert ids_a == ids_b
    c = make_env(tmp_path / "c", weights={"AAA": "0.21", "BBB": "0.20", "CCC": "0.05"})
    c.runner().run(Mode.DRY_RUN)
    assert c.records("plan")[0]["data"]["client_order_ids"]["BBB"] != ids_a["BBB"]
