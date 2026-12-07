"""Kill switch engage, block and release."""

from __future__ import annotations

import json
import os

import pytest

from trada.clock import FixedClock
from trada.journal import Journal, verify
from trada.killswitch import engage, is_engaged, release
from trada.models import Mode
from trada.state import clean_streak

from tests.support.builders import NOW, ListAlertSink, make_env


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


def _clean_session(journal, sid):
    journal.append("session_start", {"session_date": sid[:10], "mode": "paper"}, session_id=sid)
    journal.append("session_end", {"outcome": "CLEAN", "exploratory": False, "orders_planned": 1,
                                   "orders_filled": 1}, session_id=sid)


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
