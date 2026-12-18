"""Kill switch engage, block and release."""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time

import pytest

from trada.cli import main
from trada.clock import FixedClock
from trada.journal import Journal, read_records, verify
from trada.killswitch import engage, is_engaged, read_content, release
from trada.models import Mode
from trada.state import clean_streak

from tests.support.brokers import HookBroker
from tests.support.builders import FIXTURE_CONFIG, halts, ListAlertSink, make_env, NOW


@pytest.fixture
def kit(state_dir):
    clock = FixedClock(NOW)
    journal = Journal(state_dir / "journal", clock)
    return state_dir, clock, journal, ListAlertSink(journal)


def test_engage_creates_the_file_journals_and_alerts(kit):
    state_dir, clock, journal, alerts = kit
    kill = state_dir / "KILL"
    event = engage(kill, clock=clock, source="operator", trigger="manual", reason="test",
                   operator="ops", journal=journal, alerts=alerts)
    assert event == "engaged"
    assert is_engaged(kill)
    content = json.loads(kill.read_text())
    assert content["schema"] == "trada/kill/1"
    assert content["reason"] == "test" and content["operator"] == "ops"
    records = [r for r in journal.records() if r["type"] == "kill_switch"]
    assert records[0]["data"]["event"] == "engaged"
    assert alerts.sent and alerts.sent[0][0] == "kill_switch"


def test_engage_twice_keeps_the_file(kit):
    state_dir, clock, journal, alerts = kit
    kill = state_dir / "KILL"
    engage(kill, clock=clock, source="operator", trigger="manual", reason="one", journal=journal)
    before = kill.read_bytes()
    event = engage(kill, clock=clock, source="auto", trigger="broker_errors", reason="two",
                   journal=journal)
    assert event == "already_engaged"
    assert kill.read_bytes() == before
    events = [r["data"]["event"] for r in journal.records() if r["type"] == "kill_switch"]
    assert events == ["engaged", "already_engaged"]


def test_engage_without_journal_still_creates_the_file(kit):
    state_dir, clock, _, _ = kit
    engage(state_dir / "KILL", clock=clock, source="auto", trigger="journal_invalid", reason="x")
    assert is_engaged(state_dir / "KILL")


def test_journal_failure_does_not_stop_the_engage(kit):
    state_dir, clock, _, _ = kit

    class BrokenJournal:
        def append(self, *args, **kwargs):
            raise OSError("disk full")

    engage(state_dir / "KILL", clock=clock, source="auto", trigger="internal_error", reason="x",
           journal=BrokenJournal())
    assert is_engaged(state_dir / "KILL")


@pytest.mark.parametrize("form", ["empty_file", "damaged_file", "folder", "broken_link"])
def test_every_form_of_kill_file_means_engaged(state_dir, form):
    kill = state_dir / "KILL"
    if form == "empty_file":
        kill.write_bytes(b"")
    elif form == "damaged_file":
        kill.write_bytes(b"\x00{not json")
    elif form == "folder":
        kill.mkdir()
    else:
        os.symlink(state_dir / "does-not-exist", kill)
    assert is_engaged(kill)


def test_no_file_means_not_engaged(state_dir):
    assert not is_engaged(state_dir / "KILL")


@pytest.mark.parametrize("form", ["empty_file", "folder", "broken_link"])
def test_paper_session_with_any_kill_form_submits_nothing(tmp_path, form):
    env = make_env(tmp_path)
    kill = env.state.kill_path
    if form == "empty_file":
        kill.write_bytes(b"")
    elif form == "folder":
        kill.mkdir()
    else:
        os.symlink(env.state.path / "missing", kill)
    result = env.runner().run(Mode.PAPER)
    assert result.exit_code == 4
    assert result.outcome == "HALTED"
    assert env.sim.sim_order_count() == 0
    assert [r["data"]["reason"] for r in env.records("halt")] == ["kill_switch_engaged"]


def test_release_journals_operator_and_reason_and_removes_the_file(kit):
    state_dir, clock, journal, _ = kit
    kill = state_dir / "KILL"
    engage(kill, clock=clock, source="operator", trigger="manual", reason="stop", journal=journal)
    result = release(kill, journal=journal, operator="alice", reason="checked", verify_ok=True)
    assert result.status == "released"
    assert not is_engaged(kill)
    records = journal.records()
    action = [r for r in records if r["type"] == "operator_action"][-1]
    assert action["data"] == {"action": "release", "operator": "alice", "reason": "checked"}
    released = [r for r in records if r["type"] == "kill_switch"][-1]
    assert released["data"]["event"] == "released"
    assert released["data"]["operator"] == "alice"
    assert "stop" in released["data"]["old_content"]
    assert verify(journal.dir).ok


def test_release_of_a_folder_kill_switch(kit):
    state_dir, _, journal, _ = kit
    (state_dir / "KILL").mkdir()
    assert release(state_dir / "KILL", journal=journal, operator="a", reason="b",
                   verify_ok=True).status == "released"
    assert not is_engaged(state_dir / "KILL")


def test_release_when_not_engaged_writes_nothing(kit):
    state_dir, _, journal, _ = kit
    result = release(state_dir / "KILL", journal=journal, operator="a", reason="b", verify_ok=True)
    assert result.status == "not_engaged"
    assert journal.records() == []


def test_release_with_invalid_journal_is_refused(kit):
    state_dir, _, journal, _ = kit
    (state_dir / "KILL").write_text("x")
    result = release(state_dir / "KILL", journal=journal, operator="a", reason="b", verify_ok=False)
    assert result.status == "journal_invalid"
    assert is_engaged(state_dir / "KILL")


@pytest.mark.parametrize("operator,reason", [("", "r"), ("o", ""), ("  ", "r")])
def test_release_needs_operator_and_reason(kit, operator, reason):
    state_dir, _, journal, _ = kit
    (state_dir / "KILL").write_text("x")
    with pytest.raises(ValueError):
        release(state_dir / "KILL", journal=journal, operator=operator, reason=reason, verify_ok=True)


def _clean_session(journal, sid, outcome="CLEAN", orders=1):
    journal.append("session_start", {"session_date": sid[:10], "mode": "paper"}, session_id=sid)
    journal.append("session_end", {"outcome": outcome, "exploratory": False, "orders_planned": orders,
                                   "orders_filled": orders}, session_id=sid)


def test_release_resets_the_clean_streak(kit):
    state_dir, clock, journal, _ = kit
    _clean_session(journal, "2026-12-07-paper-01")
    _clean_session(journal, "2026-12-08-paper-01")
    assert clean_streak(journal.records()) == 2
    engage(state_dir / "KILL", clock=clock, source="operator", trigger="manual", reason="x",
           journal=journal)
    release(state_dir / "KILL", journal=journal, operator="a", reason="b", verify_ok=True)
    assert clean_streak(journal.records()) == 0
    _clean_session(journal, "2026-12-09-paper-01")
    assert clean_streak(journal.records()) == 1


def test_halted_session_resets_the_clean_streak(kit):
    _, _, journal, _ = kit
    # NO_CHANGE has an empty plan; the halt is a preflight halt before any plan.
    _clean_session(journal, "2026-12-07-paper-01", "CLEAN", orders=3)
    _clean_session(journal, "2026-12-08-paper-01", "NO_CHANGE", orders=0)
    _clean_session(journal, "2026-12-09-paper-01", "HALTED", orders=0)
    assert clean_streak(journal.records()) == 0
    _clean_session(journal, "2026-12-10-paper-01", "CLEAN", orders=1)
    _clean_session(journal, "2026-12-11-paper-01", "NO_CHANGE", orders=0)
    assert clean_streak(journal.records()) == 2


def test_recovery_lookup_that_raises_still_leaves_kill_engaged(tmp_path):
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


def test_symlink_to_another_file_is_engaged_and_its_target_is_not_read(tmp_path, state_dir, capsys):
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


def test_fifo_is_engaged_and_is_not_read(state_dir, capsys):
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


def test_lookup_error_means_engaged(state_dir, monkeypatch):
    def lstat_fails(path, *args, **kwargs):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(os, "lstat", lstat_fails)
    assert is_engaged(state_dir / "KILL") is True


def test_only_a_confirmed_missing_path_is_released(state_dir):
    assert is_engaged(state_dir / "KILL") is False


def test_kill_file_exists_while_another_writer_holds_the_append_lock(state_dir):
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
