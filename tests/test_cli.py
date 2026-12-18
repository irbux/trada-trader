"""CLI commands and exit codes."""

from __future__ import annotations

import json
from zoneinfo import ZoneInfo

import pytest

from trada import cli
from trada.cli import main
from trada.journal import verify

from tests.support.builders import BASIC_INPUTS, FIXTURE_CONFIG


@pytest.fixture
def run_cli(state_dir, capsys):
    def _run(*argv, config=True):
        capsys.readouterr()
        args = ["--state-dir", str(state_dir)]
        if config:
            args = ["--config", str(FIXTURE_CONFIG), *args]
        code = main([*args, *argv])
        captured = capsys.readouterr()
        return code, captured.out, captured.err
    return _run


def test_zoneinfo_loads_new_york():
    assert ZoneInfo("America/New_York").key == "America/New_York"


def test_help_exits_0(capsys):
    assert main(["--help"]) == 0
    assert "run" in capsys.readouterr().out


def test_no_command_is_a_usage_error():
    assert main([]) == 64


def test_unknown_option_is_a_usage_error(run_cli):
    assert run_cli("status", "--bogus")[0] == 64


def test_run_needs_dry_run_or_mode(run_cli):
    assert run_cli("run", "--inputs", str(BASIC_INPUTS))[0] == 64
    assert run_cli("run", "--dry-run", "--mode", "paper", "--inputs", str(BASIC_INPUTS))[0] == 64


def test_run_needs_inputs(run_cli):
    assert run_cli("run", "--dry-run")[0] == 64


def test_missing_config_setting_is_a_usage_error(run_cli):
    assert run_cli("status", config=False)[0] == 64


def test_bad_config_file_is_a_usage_error(run_cli, tmp_path):
    bad = tmp_path / "bad.toml"
    bad.write_text("schema_version = 1\n")
    code = main(["--config", str(bad), "--state-dir", str(tmp_path), "status"])
    assert code == 64


def test_settings_come_from_the_environment(state_dir, monkeypatch, capsys):
    monkeypatch.setenv("TRADA_CONFIG", str(FIXTURE_CONFIG))
    monkeypatch.setenv("TRADA_STATE_DIR", str(state_dir))
    assert main(["status"]) == 0


def test_full_cli_flow(run_cli, state_dir):
    code, out, _ = run_cli("run", "--dry-run", "--inputs", str(BASIC_INPUTS))
    assert code == 0 and "DRY_RUN_CLEAN" in out
    code, out, _ = run_cli("run", "--mode", "paper", "--inputs", str(BASIC_INPUTS))
    assert code == 0 and "outcome: CLEAN" in out
    code, out, _ = run_cli("run", "--mode", "paper", "--inputs", str(BASIC_INPUTS))
    assert code == 0 and "ALREADY_DONE" in out
    sim = json.loads((state_dir / "sim-broker.json").read_text())
    assert len(sim["orders"]) == 3
    code, out, _ = run_cli("journal", "verify")
    assert code == 0 and out.startswith("ok:")
    code, out, _ = run_cli("journal", "verify", "--json", config=False)
    assert code == 0 and json.loads(out)["ok"] is True


def test_code_commit_is_recorded(run_cli, state_dir, monkeypatch):
    monkeypatch.setenv("TRADA_CODE_COMMIT", "abc123")
    run_cli("run", "--dry-run", "--inputs", str(BASIC_INPUTS))
    from trada.journal import read_records
    start = [r for r in read_records(state_dir / "journal") if r["type"] == "session_start"][0]
    assert start["data"]["code_commit"] == "abc123"
    assert start["data"]["package_version"] == "0.3.0"


def test_kill_then_run_exits_4_and_submits_nothing(run_cli, state_dir):
    code, out, err = run_cli("kill", "--reason", "stop now", "--operator", "ops", config=False)
    assert code == 0 and (state_dir / "KILL").exists()
    assert "TRADA-ALERT" in err
    code, out, _ = run_cli("run", "--mode", "paper", "--inputs", str(BASIC_INPUTS))
    assert code == 4
    assert not (state_dir / "sim-broker.json").exists()


def test_kill_journals_the_operator_action(run_cli, state_dir):
    run_cli("kill", "--reason", "stop", config=False)
    from trada.journal import read_records
    types = [r["type"] for r in read_records(state_dir / "journal")]
    assert types[:2] == ["operator_action", "kill_switch"]


def test_kill_needs_a_reason(run_cli):
    assert run_cli("kill", config=False)[0] == 64
    assert run_cli("kill", "--reason", "", config=False)[0] == 64


def test_kill_with_a_damaged_journal_still_engages(run_cli, state_dir):
    run_cli("run", "--dry-run", "--inputs", str(BASIC_INPUTS))
    journal = state_dir / "journal"
    day = sorted(journal.glob("*.jsonl"))[0]
    day.write_bytes(day.read_bytes().replace(b'"dry-run"', b'"dry-ruN"', 1))
    before = day.read_bytes()
    code, _, err = run_cli("kill", "--reason", "x", config=False)
    assert code == 0 and (state_dir / "KILL").exists()
    assert "warning" in err
    assert day.read_bytes() == before


@pytest.mark.parametrize("argv", [
    ["release", "--reason", "x"],
    ["release", "--operator", "o"],
    ["release", "--reason", "", "--operator", "o"],
    ["release", "--reason", "x", "--operator", " "],
])
def test_release_needs_reason_and_operator(run_cli, state_dir, argv):
    (state_dir / "KILL").write_text("x")
    assert run_cli(*argv, config=False)[0] == 64
    assert (state_dir / "KILL").exists()


def test_release_flow(run_cli, state_dir):
    code, out, _ = run_cli("release", "--reason", "r", "--operator", "o", config=False)
    assert code == 3 and "not engaged" in out
    assert not (state_dir / "journal").exists()
    run_cli("kill", "--reason", "x", config=False)
    code, out, _ = run_cli("release", "--reason", "checked", "--operator", "alice", config=False)
    assert code == 0 and not (state_dir / "KILL").exists()
    assert verify(state_dir / "journal").ok
    code, out, _ = run_cli("status", "--json")
    assert json.loads(out)["clean_streak"] == 0


def test_release_with_a_damaged_journal_exits_5(run_cli, state_dir):
    run_cli("kill", "--reason", "x", config=False)
    (state_dir / "journal" / "extra.txt").write_text("x")
    code, _, err = run_cli("release", "--reason", "r", "--operator", "o", config=False)
    assert code == 5 and (state_dir / "KILL").exists()


def test_journal_verify_detects_tampering(run_cli, state_dir):
    run_cli("run", "--dry-run", "--inputs", str(BASIC_INPUTS))
    day = sorted((state_dir / "journal").glob("*.jsonl"))[0]
    day.write_bytes(day.read_bytes().replace(b'"dry-run"', b'"dry-ruN"', 1))
    code, out, _ = run_cli("journal", "verify", config=False)
    assert code == 5 and "FAILED" in out and "check hash" in out


def test_run_with_a_damaged_journal_exits_5_and_engages(run_cli, state_dir):
    run_cli("run", "--dry-run", "--inputs", str(BASIC_INPUTS))
    (state_dir / "journal" / "extra.txt").write_text("x")
    code, _, _ = run_cli("run", "--dry-run", "--inputs", str(BASIC_INPUTS))
    assert code == 5 and (state_dir / "KILL").exists()


def test_paper_above_config_mode_is_refused(tmp_path, state_dir):
    from tests.support.builders import write_config
    config = write_config(tmp_path / "c", config={"mode": '"dry-run"'})
    code = main(["--config", str(config), "--state-dir", str(state_dir), "run", "--mode", "paper",
                 "--inputs", str(BASIC_INPUTS)])
    assert code == 3 and list(state_dir.iterdir()) == []


def test_halted_paper_session_exits_3(run_cli, tmp_path):
    from tests.support.builders import write_inputs
    inputs = write_inputs(tmp_path / "i.json", weights={"AAA": "0.10", "BBB": "0.30", "CCC": "0.05"})
    code, out, _ = run_cli("run", "--mode", "paper", "--inputs", str(inputs))
    assert code == 3 and "HALTED" in out and "BREACH" in out


def test_missing_inputs_file_is_a_usage_error(run_cli, tmp_path):
    assert run_cli("run", "--dry-run", "--inputs", str(tmp_path / "none.json"))[0] == 64


def test_internal_error_exits_1(run_cli, monkeypatch):
    def boom(*args, **kwargs):
        raise RuntimeError("boom")
    monkeypatch.setattr(cli, "build_status", boom)
    assert run_cli("status")[0] == 1


def test_exit_code_2_is_not_used():
    from trada.models import ExitCode
    assert ExitCode.CERTIFY_RESERVED == 2


def test_live_with_a_missing_config_file_exits_3(tmp_path, state_dir):
    code = main(["--config", str(tmp_path / "missing.toml"), "--state-dir", str(state_dir),
                 "run", "--mode", "live", "--inputs", str(BASIC_INPUTS)])
    assert code == 3
    assert list(state_dir.iterdir()) == []


def test_live_with_a_missing_inputs_file_exits_3(tmp_path, state_dir):
    code = main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir),
                 "run", "--mode", "live", "--inputs", str(tmp_path / "missing.json")])
    assert code == 3
    assert list(state_dir.iterdir()) == []


def test_live_without_inputs_option_or_config_exits_3(state_dir):
    assert main(["--state-dir", str(state_dir), "run", "--mode", "live"]) == 3
    assert list(state_dir.iterdir()) == []
