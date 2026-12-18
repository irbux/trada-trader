"""trada status fields."""

from __future__ import annotations

import json

import pytest

from trada.cli import main
from trada.models import Mode
from trada.status import live_blockers

from tests.support.builders import FIXTURE_CONFIG, make_env


def status(env, capsys, *extra):
    capsys.readouterr()
    code = main(["--config", str(env.config.path), "--state-dir", str(env.state.path), "status", *extra])
    out = capsys.readouterr().out
    return code, out


def test_status_json_fields(tmp_path, capsys):
    env = make_env(tmp_path)
    env.runner().run(Mode.DRY_RUN)
    env.runner().run(Mode.PAPER)
    code, out = status(env, capsys, "--json")
    assert code == 0
    data = json.loads(out)
    for key in ("state_dir", "config_path", "config_hash", "limits_hash", "package_version",
                "code_commit", "mode", "broker_kind", "kill_switch", "journal", "certificate",
                "sessions", "clean_streak", "live"):
        assert key in data
    assert data["mode"] == "paper" and data["broker_kind"] == "simulated"
    assert data["kill_switch"] == {"engaged": False, "content": None}
    assert data["journal"]["ok"] is True and data["journal"]["last_seq"] > 0
    assert data["certificate"]["status"] == "missing"
    assert [s["session_id"] for s in data["sessions"]] == ["2026-12-07-paper-01", "2026-12-07-dry-run-01"]
    assert data["sessions"][0] == {"session_id": "2026-12-07-paper-01", "mode": "paper",
                                   "outcome": "CLEAN", "exploratory": True, "orders": 3}
    assert data["clean_streak"] == 0  # every trada-0003 session is exploratory
    live = data["live"]
    assert live["message"] == "Live mode is locked in this version."
    assert len(live["conditions"]) == 6
    assert [c["state"] for c in live["conditions"][3:]] == ["blocked"] * 3


def test_status_text_and_kill_switch(tmp_path, capsys):
    env = make_env(tmp_path)
    env.state.kill_path.write_text('{"reason": "x"}')
    code, out = status(env, capsys)
    assert code == 0
    assert "kill_switch:     ENGAGED" in out
    assert "Live mode is locked in this version." in out
    assert "(none)" in out


def test_status_shows_incomplete_session_and_limits_count(tmp_path, capsys):
    env = make_env(tmp_path, config={"last_sessions": "2"})
    for i in range(3):
        env.runner().run(Mode.DRY_RUN)
    env.journal.append("session_start", {"session_date": "2026-12-07", "mode": "paper"},
                       session_id="2026-12-07-paper-09")
    code, out = status(env, capsys, "--json")
    sessions = json.loads(out)["sessions"]
    assert len(sessions) == 2
    assert sessions[0]["outcome"] == "INCOMPLETE"


def test_status_is_read_only(tmp_path, capsys):
    env = make_env(tmp_path)
    before = sorted(p.name for p in env.state.path.iterdir())
    status(env, capsys)
    assert sorted(p.name for p in env.state.path.iterdir()) == before


def test_status_with_damaged_journal(tmp_path, capsys):
    env = make_env(tmp_path)
    env.runner().run(Mode.DRY_RUN)
    (env.state.journal_dir / "extra").write_text("x")
    code, out = status(env, capsys, "--json")
    data = json.loads(out)
    assert code == 0 and data["journal"]["ok"] is False
    assert data["live"]["conditions"][2]["state"] == "blocked"


CONDITIONS = ["certificate identity match", "20 clean paper sessions in a row from the same identity",
              "kill switch",
              "owner authorization file", "config plus environment switch", "live credentials"]


def test_status_lists_the_6_live_conditions_in_json_and_text(state_dir, capsys):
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


def test_status_says_same_identity_in_text_and_json(state_dir, capsys):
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


def test_condition_stays_blocked_with_a_long_streak():
    conditions = live_blockers(certificate_status="ok", streak=25, kill_engaged=False, journal_ok=True)
    assert conditions[1]["state"] == "blocked"
    assert [c["state"] for c in conditions[3:]] == ["blocked"] * 3


@pytest.mark.parametrize("certificate_status,state", [
    ("missing", "blocked"), ("expired", "blocked"), ("identity_mismatch", "blocked"), ("ok", "met")])
def test_certificate_condition_follows_the_certificate_status(certificate_status, state):
    conditions = live_blockers(certificate_status=certificate_status, streak=0, kill_engaged=False,
                               journal_ok=True)
    assert conditions[0]["state"] == state
