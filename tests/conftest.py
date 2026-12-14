"""Test setup: temporary folder inside the repository, socket guard, env cleanup."""

from __future__ import annotations

import os
import socket
# Import ssl before the socket guard replaces socket.socket: ssl subclasses it at import.
# Without this, a module that imports trada_fetch inside a test fails when it runs alone
# (an order dependence). The guard still blocks every socket a test opens.
import ssl  # noqa: F401
from pathlib import Path

import pytest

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


class NetworkBlocked(AssertionError):
    pass


def _blocked(*args: object, **kwargs: object) -> None:
    raise NetworkBlocked("a test tried to open a network socket")


@pytest.fixture(autouse=True)
def socket_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(socket, "socket", _blocked)
    monkeypatch.setattr(socket, "create_connection", _blocked)
    monkeypatch.setattr(socket, "getaddrinfo", _blocked)


class FsyncCounter:
    """Counts ``os.fsync`` calls. The host disk makes a real fsync slow (about 0.5 s)."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, fd: int) -> None:
        os.fstat(fd)  # still fails on a bad file descriptor
        self.calls += 1


@pytest.fixture(autouse=True)
def fsync_counter(monkeypatch: pytest.MonkeyPatch) -> FsyncCounter:
    counter = FsyncCounter()
    monkeypatch.setattr(os, "fsync", counter)
    return counter


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    monkeypatch.delenv("TRADA_STATE_DIR", raising=False)
    monkeypatch.delenv("TRADA_CODE_COMMIT", raising=False)
    # The vendor credential and endpoint are injected per test; no ambient key or URL
    # leaks into a test (E1). Tests never use a real key.
    monkeypatch.delenv("EODHD_API_TOKEN", raising=False)
    monkeypatch.delenv("EODHD_API_URL", raising=False)
    # The registration id selects the registration files; the code has no default id
    # (draft 3.2). The existing fetch tests use base-trend-001; a test of another id, or
    # of a missing id, sets or removes it.
    monkeypatch.setenv("TRADA_REGISTRATION", "base-trend-001")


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
