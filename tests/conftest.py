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


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config: pytest.Config) -> None:
    # Every test state directory is a tmp_path below <repository root>/.tmp/pytest.
    if not config.option.basetemp:
        # pytest creates the base folder but not its parent.
        (REPO_ROOT / ".tmp").mkdir(exist_ok=True)
        config.option.basetemp = str(REPO_ROOT / ".tmp" / "pytest")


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
