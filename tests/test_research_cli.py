"""Step 5 tests: the backtest CLI (T50, T57), the ledger (T56), the guard (T52)."""

from __future__ import annotations

import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from trada.cli import main
from trada.clock import FixedClock
from trada.research.ledger import Ledger, init_ledger
from tests.support.backtest import D, calendar

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / "config" / "trada.toml"
PREREG = REPO / "prereg" / "base-trend-001.toml"
CAL = calendar()
UTC = __import__("datetime").timezone.utc
NOW = __import__("datetime").datetime(2026, 12, 9, 12, tzinfo=UTC)


def _fixture(tmp_path):
    symbols = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"]
    doc = {"schema": "trada/synthetic/1", "seed": 7, "symbols": symbols,
           "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    path = tmp_path / "fixture.json"
    path.write_text(json.dumps(doc))
    return path


def test_t50_synthetic_backtest_cli(tmp_path, capsys):
    fixture = _fixture(tmp_path)
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--synthetic", str(fixture), "--start", "2005-01-03", "--end", "2006-06-30",
                 "--variant", "1"])
    out = capsys.readouterr().out
    assert code == 0
    assert "SYNTHETIC DATA" in out
    assert "SPY buy-and-hold" in out
    assert "not a certificate" in out


def test_t50_synthetic_all_variants(tmp_path, capsys):
    fixture = _fixture(tmp_path)
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--synthetic", str(fixture), "--start", "2005-01-03", "--end", "2006-06-30",
                 "--variant", "all"])
    out = capsys.readouterr().out
    assert code == 0
    assert "variant 6" in out
    assert "winner:" in out


def test_t57_real_data_refuses_other_pair(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(tmp_path))
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--window", "train-1", "--pair", "2,0"])
    assert code == 64


def test_t56_ledger_chain(tmp_path):
    clock = FixedClock(NOW)
    record = init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    assert record["type"] == "genesis"
    ledger = Ledger(tmp_path, clock)
    assert ledger.identity() == record["hash"]
    ledger.append("run_started", {"run": "x"})
    ledger.append("run_completed", {"report": "sha256:r"})
    ok, detail = ledger.verify()
    assert ok
    # A broken chain is refused.
    lines = ledger.path.read_text().splitlines()
    tampered = json.loads(lines[1])
    tampered["data"] = {"run": "tampered"}
    lines[1] = json.dumps(tampered)
    ledger.path.write_text("\n".join(lines) + "\n")
    ok2, _ = ledger.verify()
    assert not ok2


def test_t56_init_refuses_second_time(tmp_path):
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    with pytest.raises(Exception):
        init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")


def _git_repo(tmp_path):
    repo = tmp_path / "repo"
    (repo / "prereg").mkdir(parents=True)
    for name in ("base-trend-001.toml", "base-trend-001.evidence.md",
                 "base-trend-001.resolutions.toml", "base-trend-001.approval.toml"):
        (repo / "prereg" / name).write_bytes((REPO / "prereg" / name).read_bytes())
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=repo, check=True)
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-qm", "proposal"], cwd=repo, check=True)
    return repo


def test_t52_guard_refuses_without_build_and_vintage(tmp_path):
    from trada.config import load_limits
    from trada.research.guard import authorize_real_run
    import trada
    repo = _git_repo(tmp_path)
    # The approval names b2c9673, which is not in this temp repo: the guard refuses.
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    result = authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                                sizing_config=None, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=tmp_path / "research",
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert not result.ok
    assert result.errors