"""Test setup: temporary folder inside the repository, socket guard, env cleanup."""

from __future__ import annotations

import os
# Import ssl before the socket guard replaces socket.socket: ssl subclasses it at import.
# Without this, a module that imports trada_fetch inside a test fails when it runs alone
# (an order dependence). The guard still blocks every socket a test opens.
import ssl  # noqa: F401
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

if TYPE_CHECKING:
    from tests.support.fetch_env import Handoff

from tests.support.isolation import (
    FsyncCounter,
    block_sockets,
    clean_environment,
    count_fsync,
    isolate,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def session_basetemp(root: Path, pid: int) -> Path:
    """The base folder of 1 test session: <root>/.tmp/pytest/run-<pid>.

    pytest removes its whole base folder when a session starts. With 1 shared folder, a
    second session (for example a side run while the full suite runs) removed the
    tmp_path trees of the first session, and a test of the first session failed with a
    missing file. This was the cause of the PR #9 failure of
    test_invalid_supply_is_refused[notice_on_ex], which passed alone. Each session now
    has its own folder. The folders of sessions that ended are removed here."""
    import shutil
    parent = root / ".tmp" / "pytest"
    parent.mkdir(parents=True, exist_ok=True)
    for old in parent.glob("run-*"):
        try:
            other = int(old.name[4:])
        except ValueError:
            continue
        if other != pid and not _pid_alive(other):
            for path in old.rglob("*"):
                try:
                    os.chmod(path, 0o777)
                except OSError:
                    pass
            shutil.rmtree(old, ignore_errors=True)
    return parent / f"run-{pid}"


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Every test state directory is a tmp_path below <repository root>/.tmp/pytest.
    if not config.option.basetemp:
        config.option.basetemp = str(session_basetemp(REPO_ROOT, os.getpid()))
    # Tests that share one expensive run carry an xdist_group mark. "-n" alone schedules
    # with "load", which ignores the mark; "loadgroup" sends each group to one worker, so
    # the shared run is built once. A worker parses the command line again, so it gets
    # the setting from the controller (pytest_configure_node) to report the groups.
    if getattr(config.option, "dist", None) == "load":
        config.option.dist = "loadgroup"
    workerinput = getattr(config, "workerinput", None)
    if workerinput is not None and workerinput.get("loadgroup"):
        config.option.loadgroup = True


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node) -> None:
    node.workerinput["loadgroup"] = node.config.getvalue("dist") == "loadgroup"


@pytest.fixture(autouse=True)
def socket_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    block_sockets(monkeypatch)


@pytest.fixture(autouse=True)
def fsync_counter(monkeypatch: pytest.MonkeyPatch) -> FsyncCounter:
    return count_fsync(monkeypatch)


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    clean_environment(monkeypatch)


@pytest.fixture(autouse=True)
def restore_tmp_write(tmp_path: Path):
    """The provenance tests make a checkout read-only (R-1). Restore write permission
    after the test so pytest can clean the temporary tree."""
    yield
    for path in tmp_path.rglob("*"):
        try:
            os.chmod(path, 0o777)
        except OSError:
            pass
    try:
        os.chmod(tmp_path, 0o777)
    except OSError:
        pass


@pytest.fixture
def state_dir(tmp_path: Path) -> Path:
    path = tmp_path / "state"
    path.mkdir()
    return path


@pytest.fixture(scope="session")
def accepted_all_variants(tmp_path_factory: pytest.TempPathFactory) -> Handoff:
    """One clean delivery of every registered series, fetched, snapshotted and accepted
    as vintage 1, then all 6 variants of train-1 run with --json. Tests that read it
    must carry ``@pytest.mark.xdist_group("accepted-all-variants")``."""
    from tests.support.fetch_env import REPO, _delivery, handoff
    from trada.prereg import load_registration

    with pytest.MonkeyPatch.context() as mp:
        isolate(mp)
        p = load_registration(REPO / "prereg" / "base-trend-001.toml")
        return handoff(tmp_path_factory.mktemp("accepted-all-variants"), mp, _delivery(p))
