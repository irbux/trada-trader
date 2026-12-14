"""State directory rules."""

from __future__ import annotations

from pathlib import Path

import pytest

from trada.cli import main
from trada.state import StateDir, StateDirMissing, StateLocked

from tests.support.builders import BASIC_INPUTS, FIXTURE_CONFIG


def test_missing_state_dir_is_an_error_and_is_not_created(tmp_path):
    missing = tmp_path / "nope"
    with pytest.raises(StateDirMissing):
        StateDir(missing)
    assert not missing.exists()


@pytest.mark.parametrize("argv", [
    ["run", "--dry-run", "--inputs", str(BASIC_INPUTS)],
    ["status"],
    ["kill", "--reason", "x"],
    ["release", "--reason", "x", "--operator", "y"],
    ["journal", "verify"],
])
def test_cli_with_missing_state_dir_exits_6(tmp_path, argv):
    missing = tmp_path / "nope"
    code = main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(missing), *argv])
    assert code == 6
    assert not missing.exists()


def test_state_dir_that_is_a_file_is_an_error(tmp_path):
    path = tmp_path / "file"
    path.write_text("x")
    with pytest.raises(StateDirMissing):
        StateDir(path)


def test_session_lock_is_exclusive(state_dir):
    state = StateDir(state_dir)
    with state.session_lock():
        with pytest.raises(StateLocked):
            with state.session_lock():
                pass
    with state.session_lock():
        pass


def test_cli_run_with_held_lock_exits_6(state_dir):
    state = StateDir(state_dir)
    with state.session_lock():
        code = main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir),
                     "run", "--mode", "paper", "--inputs", str(BASIC_INPUTS)])
    assert code == 6
    assert not (state_dir / "journal").exists()


def test_cli_release_with_held_lock_exits_6(state_dir):
    (state_dir / "KILL").write_text("x")
    with StateDir(state_dir).session_lock():
        code = main(["--state-dir", str(state_dir), "release", "--reason", "r", "--operator", "o"])
    assert code == 6
    assert (state_dir / "KILL").exists()


def test_test_state_dirs_are_inside_the_session_base_folder(tmp_path, request):
    """With no --basetemp, the base folder is inside the repository (see the hook tests in
    test_bt002_moved_items.py); an explicit --basetemp is kept."""
    from tests.conftest import REPO_ROOT
    args = request.config.invocation_params.args
    explicit = any(a == "--basetemp" or a.startswith("--basetemp=") for a in args)
    expected = Path(request.config.option.basetemp).resolve() if explicit else REPO_ROOT / ".tmp"
    assert expected in tmp_path.resolve().parents
