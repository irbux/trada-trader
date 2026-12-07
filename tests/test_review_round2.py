"""Regression tests for the second review round on trada-trader PR #5 (commit 2077343).

The test names start with r1 to r7, in the priority order of the review.
"""

from __future__ import annotations

import ast
import dataclasses
import fcntl
import os
import threading
import time
from pathlib import Path

import pytest

import trada
import trada.journal as journal_module
from trada.broker.base import BrokerUnavailable
from trada.canonical import canonical_dumps, hash_canonical
from trada.certificate import CertificateContext, basic_certificate_check
from trada.cli import main
from trada.clock import FixedClock
from trada.journal import Journal, JournalError, read_records, verify
from trada.models import Mode
from trada.session import SubmissionRefused
from trada.status import live_blockers

from tests.support.brokers import HookBroker
from tests.support.builders import FIXTURE_CONFIG, NOW, make_env

PACKAGE_DIR = Path(trada.__file__).resolve().parent


def halts(env):
    return [r["data"]["reason"] for r in env.records("halt")]


def order_events(env, event):
    return [r["data"]["client_order_id"] for r in env.records("order") if r["data"]["event"] == event]


def assert_each_fill_once(env, expected_filled=3):
    fills = [r["data"]["client_order_id"] for r in env.records("fill")]
    finals = order_events(env, "final")
    assert len(fills) == len(set(fills)) == expected_filled, fills
    assert len(finals) == len(set(finals)) == 3, finals
    end = env.records("session_end")[-1]["data"]
    assert end["orders_filled"] == expected_filled


# ----- r1: settlement is safe to run more than once -----

class ListingFails(HookBroker):
    """The reconciliation listing (open_only=False) fails ``times`` times."""

    def __init__(self, inner, times, error):
        super().__init__(inner)
        self.times = times
        self.error = error
        self.on_fail = None

    def list_orders(self, *, since, open_only=False):
        if not open_only and self.times > 0:
            self.times -= 1
            if self.on_fail:
                self.on_fail()
            raise self.error
        return super().list_orders(since=since, open_only=open_only)


def test_r1_post_session_failure_does_not_duplicate_fills(tmp_path):
    env = make_env(tmp_path)
    broker = ListingFails(env.sim, 1, RuntimeError("listing failed"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 1
    assert env.sim.sim_order_count() == 3
    assert_each_fill_once(env)
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"] == {"matched": True, "differences": []}
    assert env.kill_engaged  # internal error after submission start
    assert "internal_error" in halts(env)


def test_r1_post_session_broker_errors_halt_and_settle_once(tmp_path):
    env = make_env(tmp_path)
    broker = ListingFails(env.sim, 3, BrokerUnavailable("listing down"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert [r["data"]["trigger"] for r in env.records("kill_switch")] == ["broker_errors"]
    assert "broker_errors" in halts(env)
    assert_each_fill_once(env)
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True


def test_r1_broker_that_keeps_failing_still_halts_without_duplicates(tmp_path):
    env = make_env(tmp_path)
    broker = ListingFails(env.sim, 100, BrokerUnavailable("listing down"))
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    assert env.kill_engaged
    assert "broker_errors" in halts(env)
    assert env.records("reconciliation") == []
    assert_each_fill_once(env)


def test_r1_partial_settlement_journals_only_the_open_orders(tmp_path):
    env = make_env(tmp_path)

    class HideBBB(ListingFails):
        hide = True

        def get_order_by_client_id(self, cid):
            order = super().get_order_by_client_id(cid)
            if order is not None and self.hide and order.symbol == "BBB":
                return dataclasses.replace(order, status="accepted", filled_qty=order.qty * 0,
                                           filled_avg_price=None)
            return order

    broker = HideBBB(env.sim, 1, RuntimeError("listing failed"))

    def reveal():
        broker.hide = False

    broker.on_fail = reveal
    result = env.runner(broker).run(Mode.PAPER)
    assert result.outcome == "HALTED"
    finals = order_events(env, "final")
    # AAA and CCC were final in the normal path; BBB only in the settlement.
    assert sorted(cid[12:15] for cid in finals) == ["AAA", "BBB", "CCC"]
    assert finals[-1][12:15] == "BBB"
    assert_each_fill_once(env)
    recon = env.records("reconciliation")
    assert len(recon) == 1 and recon[0]["data"]["matched"] is True


# ----- r2: submit() is bound to the runner's locked session and the journaled mode -----

def test_r2_released_context_without_session_end_submits_nothing(tmp_path):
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


def test_r2_claimed_mode_that_disagrees_with_the_journal_submits_nothing(tmp_path):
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


def test_r2_another_runner_cannot_submit_for_a_session_it_does_not_hold(tmp_path):
    env = make_env(tmp_path)
    runner = env.runner()
    other = env.runner()
    with runner.open_session(Mode.PAPER) as session:
        dry = runner.dry_run(session)
        with pytest.raises(SubmissionRefused) as info:
            other.submit(session, dry.checked)
        assert info.value.reason == "no_active_session"
    assert env.sim.sim_order_count() == 0


# ----- r3: the broker call is in submit(); _submit_one has one caller -----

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


def test_r3_submit_order_is_called_only_in_submit():
    found = []
    for path in sorted(PACKAGE_DIR.rglob("*.py")):
        for func, line in _calls(ast.parse(path.read_text()), _is_attr_call("submit_order")):
            found.append((path.name, func))
    assert found == [("session.py", "submit")]


def test_r3_submit_one_has_one_caller_after_the_checked_plan_gate():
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


# ----- r4: KILL exists before any journal wait -----

def test_r4_kill_file_exists_while_another_writer_holds_the_append_lock(state_dir):
    journal = Journal(state_dir / "journal", FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "b"})
    fd = os.open(state_dir / "journal" / ".lock", os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    codes = []
    thread = threading.Thread(target=lambda: codes.append(
        main(["--state-dir", str(state_dir), "kill", "--reason", "stop"])), daemon=True)
    try:
        thread.start()
        deadline = time.monotonic() + 5
        while not (state_dir / "KILL").exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert (state_dir / "KILL").exists()
        assert thread.is_alive()  # the kill command still waits for the journal
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    thread.join(5)
    assert codes == [0]
    types = [r["type"] for r in read_records(state_dir / "journal")]
    assert types[-3:] == ["operator_action", "kill_switch", "alert"]
    assert verify(state_dir / "journal").ok


# ----- r5: journal lock race and HEAD.tmp safety -----

def test_r5a_two_first_appends_to_an_empty_folder(tmp_path):
    jdir = tmp_path / "journal"
    barrier = threading.Barrier(2)
    errors = []

    def append(n):
        try:
            barrier.wait()
            Journal(jdir, FixedClock(NOW)).append("alert", {"kind": "a", "message": str(n)})
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=append, args=(n,)) for n in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(5)
    assert errors == []
    result = verify(jdir)
    assert result.ok and result.records == 2


def test_r5a_verify_retries_under_the_lock_when_a_first_append_appears(tmp_path, monkeypatch):
    # The bytes of the first record, built in another folder with the same clock.
    ref = tmp_path / "ref"
    Journal(ref, FixedClock(NOW)).append("alert", {"kind": "a", "message": "1"})
    line = (ref / "2026-12-07.jsonl").read_bytes()
    head = (ref / "HEAD").read_bytes()
    jdir = tmp_path / "journal"
    jdir.mkdir()
    real = journal_module._verify_snapshot
    seen = []

    def racing(directory):
        if not seen:
            # A first append starts while verify reads without a lock file.
            fd = os.open(jdir / ".lock", os.O_RDWR | os.O_CREAT)
            fcntl.flock(fd, fcntl.LOCK_EX)
            with open(jdir / "2026-12-07.jsonl", "ab") as handle:
                handle.write(line[:20])

            def finish():
                time.sleep(0.2)
                with open(jdir / "2026-12-07.jsonl", "ab") as handle:
                    handle.write(line[20:])
                (jdir / "HEAD").write_bytes(head)
                fcntl.flock(fd, fcntl.LOCK_UN)
                os.close(fd)

            threading.Thread(target=finish, daemon=True).start()
        result = real(directory)
        seen.append(result)
        return result

    monkeypatch.setattr(journal_module, "_verify_snapshot", racing)
    result = verify(jdir)
    assert not seen[0].ok  # the unlocked read saw the partial first append
    assert len(seen) == 2
    assert result.ok and result.records == 1


def _one_record_journal(tmp_path):
    jdir = tmp_path / "journal"
    journal = Journal(jdir, FixedClock(NOW))
    journal.append("alert", {"kind": "a", "message": "1"})
    return jdir, journal


def test_r5b_head_tmp_folder_fails_verify_and_blocks_append(tmp_path):
    jdir, journal = _one_record_journal(tmp_path)
    (jdir / "HEAD.tmp").mkdir()
    result = verify(jdir)
    assert not result.ok and result.failure.check == "unexpected_file"
    day, head = jdir / "2026-12-07.jsonl", jdir / "HEAD"
    day_before, head_before = day.read_bytes(), head.read_bytes()
    with pytest.raises(JournalError):
        journal.append("alert", {"kind": "a", "message": "2"})
    # Round 3, item 3: a refused append changes nothing.
    assert day.read_bytes() == day_before
    assert head.read_bytes() == head_before
    (jdir / "HEAD.tmp").rmdir()
    result = verify(jdir)
    assert result.ok and result.warnings == [] and result.last_seq == 1


def test_r5b_head_tmp_symlink_fails_verify_and_is_never_written_through(tmp_path):
    jdir, journal = _one_record_journal(tmp_path)
    target = tmp_path / "target.txt"
    target.write_text("keep me")
    os.symlink(target, jdir / "HEAD.tmp")
    result = verify(jdir)
    assert not result.ok and result.failure.check == "unexpected_file"
    day_before = (jdir / "2026-12-07.jsonl").read_bytes()
    head_before = (jdir / "HEAD").read_bytes()
    with pytest.raises(JournalError):
        journal.append("alert", {"kind": "a", "message": "2"})
    assert target.read_text() == "keep me"
    assert (jdir / "2026-12-07.jsonl").read_bytes() == day_before
    assert (jdir / "HEAD").read_bytes() == head_before


def test_r5b_head_symlink_fails_verify(tmp_path):
    jdir, _ = _one_record_journal(tmp_path)
    real_head = tmp_path / "head-copy"
    real_head.write_bytes((jdir / "HEAD").read_bytes())
    (jdir / "HEAD").unlink()
    os.symlink(real_head, jdir / "HEAD")
    assert not verify(jdir).ok


def test_r5b_ordinary_leftover_head_tmp_is_recovered(tmp_path):
    jdir, journal = _one_record_journal(tmp_path)
    (jdir / "HEAD.tmp").write_text("partial")
    assert verify(jdir).ok
    journal.append("alert", {"kind": "a", "message": "2"})
    assert not (jdir / "HEAD.tmp").exists()
    result = verify(jdir)
    assert result.ok and result.last_seq == 2


# ----- r6: a demo certificate with a fractional value still blocks -----

def _write_demo_with_float(path):
    doc = {"result": "pass", "demo": True, "created_at": "2026-12-01T00:00:00Z", "identity": {}}
    doc["content_hash"] = hash_canonical(doc)
    text = canonical_dumps(doc)[:-1] + ',"score":0.5}'
    path.write_text(text)


def test_r6_demo_certificate_with_a_fractional_value_is_demo(tmp_path):
    path = tmp_path / "certificate.json"
    _write_demo_with_float(path)
    result = basic_certificate_check(CertificateContext(path, NOW, None, 90))
    assert result.status == "demo" and result.blocks_paper


def test_r6_non_demo_certificate_with_a_fractional_value_is_unreadable(tmp_path):
    path = tmp_path / "certificate.json"
    path.write_text('{"result":"pass","demo":false,"created_at":"2026-12-01T00:00:00Z",'
                    '"identity":{},"content_hash":"x","score":0.5}')
    assert basic_certificate_check(CertificateContext(path, NOW, None, 90)).status == "unreadable"


def test_r6_demo_certificate_with_a_fractional_value_blocks_the_session(tmp_path):
    env = make_env(tmp_path)
    _write_demo_with_float(env.state.path / "certificate.json")
    result = env.runner().run(Mode.PAPER)
    assert result.outcome == "HALTED" and result.exit_code == 3
    assert env.records("certificate_check")[0]["data"]["status"] == "demo"
    assert env.records("submission_start") == []
    assert env.sim.sim_order_count() == 0


# ----- r7: the 20 clean sessions must share one identity -----

def test_r7_status_says_same_identity_in_text_and_json(state_dir, capsys):
    base = ["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir), "status"]
    capsys.readouterr()
    assert main([*base, "--json"]) == 0
    import json
    condition = json.loads(capsys.readouterr().out)["live"]["conditions"][1]
    assert "same identity" in condition["name"]
    assert "same running identity" in condition["detail"]
    assert condition["state"] == "blocked"
    assert main(base) == 0
    text = capsys.readouterr().out
    assert "2. 20 clean paper sessions in a row from the same identity: blocked" in text
    assert "same running identity" in text


def test_r7_condition_stays_blocked_with_a_long_streak():
    conditions = live_blockers(certificate_status="ok", streak=25, kill_engaged=False, journal_ok=True)
    assert conditions[1]["state"] == "blocked"
    assert [c["state"] for c in conditions[3:]] == ["blocked"] * 3
