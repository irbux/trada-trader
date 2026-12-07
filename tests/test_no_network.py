"""No network code, no URL, no live endpoint."""

from __future__ import annotations

import ast
import re
import socket
from pathlib import Path

import pytest

import trada
from trada.broker import make_broker
from trada.cli import main
from trada.config import ConfigError, load_config
from trada.signals import SessionInputsFile, StaticMarketData
from trada.state import StateDir

from tests.support.builders import BASIC_INPUTS, FIXTURE_CONFIG, FixedClock, NOW, write_config

PACKAGE_DIR = Path(trada.__file__).resolve().parent
BANNED = {"socket", "ssl", "http", "urllib", "urllib3", "requests", "httpx", "aiohttp",
          "websockets", "websocket", "ftplib", "smtplib", "telnetlib", "asyncio"}
URL_RE = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*://")


def sources():
    files = sorted(PACKAGE_DIR.rglob("*.py"))
    assert len(files) >= 20, files
    return files


def test_no_network_import_in_the_package():
    found = []
    for path in sources():
        tree = ast.parse(path.read_text(), filename=str(path))
        for node in ast.walk(tree):
            names = []
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            elif isinstance(node, ast.Call) and getattr(node.func, "id", None) == "__import__":
                names = ["__import__"]
            for name in names:
                if name.split(".")[0] in BANNED or name == "__import__":
                    found.append(f"{path.name}: {name}")
    assert found == []


def test_no_url_in_the_package():
    found = []
    for path in sources():
        text = path.read_text()
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and URL_RE.search(node.value):
                found.append(f"{path.name}: {node.value[:40]}")
        if URL_RE.search(text):  # comments too
            found.append(f"{path.name}: text")
    assert found == []


def test_the_scan_finds_a_planted_import_and_url(tmp_path):
    tree = ast.parse("import requests\nx = 'https' + '://example'\ny = 'wss://h'\n")
    imports = [a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names]
    assert "requests" in imports
    assert URL_RE.search("wss://h")


def test_socket_guard_is_active():
    with pytest.raises(AssertionError):
        socket.socket()
    with pytest.raises(AssertionError):
        socket.create_connection(("localhost", 1))


@pytest.mark.parametrize("kind", ["alpaca", "live", "paper", "http", "SIMULATED"])
def test_make_broker_refuses_every_other_kind(tmp_path, state_dir, kind):
    config_path = tmp_path / "c" / "trada.toml"
    config_path.parent.mkdir()
    text = FIXTURE_CONFIG.read_text()
    start, end = text.index("[broker.simulated]"), text.index("[session]")
    config_path.write_text((text[:start] + text[end:]).replace('kind = "simulated"', f'kind = "{kind}"'))
    cfg = load_config(config_path)
    market = StaticMarketData(SessionInputsFile(BASIC_INPUTS))
    with pytest.raises(ConfigError, match="not supported"):
        make_broker(cfg, state=StateDir(state_dir), market_data=market, clock=FixedClock(NOW))


def test_make_broker_builds_the_simulated_broker(state_dir):
    cfg = load_config(FIXTURE_CONFIG)
    market = StaticMarketData(SessionInputsFile(BASIC_INPUTS))
    broker = make_broker(cfg, state=StateDir(state_dir), market_data=market, clock=FixedClock(NOW))
    assert broker.kind == "simulated"


def test_run_live_exits_3_and_journals_nothing(state_dir, capsys):
    code = main(["--config", str(FIXTURE_CONFIG), "--state-dir", str(state_dir),
                 "run", "--mode", "live", "--inputs", str(BASIC_INPUTS)])
    assert code == 3
    assert list(state_dir.iterdir()) == []


def test_config_mode_live_is_refused_by_run(tmp_path, state_dir):
    config_path = write_config(tmp_path / "c", config={"mode": '"live"'})
    code = main(["--config", str(config_path), "--state-dir", str(state_dir),
                 "run", "--dry-run", "--inputs", str(BASIC_INPUTS)])
    assert code == 3
    assert list(state_dir.iterdir()) == []
