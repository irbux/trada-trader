"""The process state every test runs in: no network socket, no real fsync, a clean
environment. The autouse fixtures in conftest.py apply it to each test; a fixture that
is shared by several tests applies it while it builds its data."""

from __future__ import annotations

import os
import socket

import pytest


class NetworkBlocked(AssertionError):
    pass


def _blocked(*args: object, **kwargs: object) -> None:
    raise NetworkBlocked("a test tried to open a network socket")


def block_sockets(monkeypatch: pytest.MonkeyPatch) -> None:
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


def count_fsync(monkeypatch: pytest.MonkeyPatch) -> FsyncCounter:
    counter = FsyncCounter()
    monkeypatch.setattr(os, "fsync", counter)
    return counter


def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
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


def isolate(monkeypatch: pytest.MonkeyPatch) -> None:
    block_sockets(monkeypatch)
    count_fsync(monkeypatch)
    clean_environment(monkeypatch)
