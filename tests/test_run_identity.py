"""The run identity: its required inputs and the dated parameter schedule."""

import json
from dataclasses import replace
from pathlib import Path

import trada
from trada.canonical import sha256_hex
from trada.cli import _run_identity, main
from trada.clock import FixedClock
from trada.config import load_limits, SizingConfig
from trada.prereg import load_approval, load_build
from trada.research.guard import authorize_real_run
from trada.research.ledger import Ledger

from tests.support.backtest import calendar
from tests.support.bt002 import accept, git
from tests.support.fetch_env import NOW
from tests.test_research_cli import _complete_scenario, _provenance, CONFIG, REPO


def test_the_run_identity_labels_the_first_shv_session(tmp_path, monkeypatch, capsys):
    from tests.support.bt002 import passing_env
    from tests.support.fetch_env import _guarded
    env = passing_env(tmp_path, monkeypatch)
    accept(env)
    monkeypatch.setenv("TRADA_CODE_COMMIT", git(env.repo, "rev-parse", "HEAD"))
    code, out, err, _ = _guarded(env.repo, monkeypatch, capsys, variant="1",
                                 reg=env.prereg_dir / "base-trend-002.toml")
    assert code == 0, err
    identity = json.loads(out)["identity"]
    assert identity["risk_free_proxy_first_session"] == "2007-01-11"
    assert identity["risk_free_train1_convention"] == "rate_zero_before_proxy_inception"


CAL = calendar()


PKG = Path(trada.__file__).resolve().parent


def _guard(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    head = _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    result = authorize_real_run(prereg_dir=repo / "prereg", registration_id="base-trend-001", limits=limits, sizing_config=sizing,
                                allowed_symbols=limits.allowed_symbols, calendar=CAL,
                                research_dir=research, package_dir=PKG, window="train-1", pair=(1, 0))
    assert result.ok, result.errors
    return repo, research, p, result, limits, sizing, head


def _identity(p, result, limits, sizing, repo, guard=None):
    approval = load_approval(repo / "prereg" / "base-trend-001.approval.toml")
    build = load_build(repo / "prereg" / "base-trend-001.build.toml")
    return _run_identity(p, approval, build, result.vintage, CAL, limits, sizing, PKG,
                         "train-1", (1, 0), result.vintage.snapshot_digest,
                         guard=guard if guard is not None else result)


def test_identity_binds_the_required_inputs(tmp_path, monkeypatch):
    repo, research, p, result, limits, sizing, head = _guard(tmp_path, monkeypatch)
    identity = _identity(p, result, limits, sizing, repo)
    assert identity["resolutions_sha256"] == sha256_hex(
        (repo / "prereg" / "base-trend-001.resolutions.toml").read_bytes())
    assert identity["evidence_sha256"] == sha256_hex(
        (repo / "prereg" / "base-trend-001.evidence.md").read_bytes())
    assert identity["vintages_sha256"] == sha256_hex(
        (repo / "prereg" / "base-trend-001.vintages.toml").read_bytes())
    assert identity["image_code_commit"] == head
    assert identity["initial_state_digest"]


def test_each_required_input_changes_the_identity(tmp_path, monkeypatch):
    repo, research, p, result, limits, sizing, head = _guard(tmp_path, monkeypatch)
    base = _identity(p, result, limits, sizing, repo)
    for field in ("resolutions_sha256", "evidence_sha256", "vintages_sha256", "initial_state_digest"):
        changed = replace(result, **{field: "sha256:changed"})
        ident = _identity(p, result, limits, sizing, repo, guard=changed)
        assert ident["hash"] != base["hash"], field


def test_identity_has_the_dated_parameter_schedule(tmp_path, monkeypatch, capsys):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "4"])
    capsys.readouterr()
    assert code == 0
    ledger = Ledger(research, FixedClock(NOW))
    completed = [r for r in ledger.records() if r["type"] == "run_completed"]
    seq = completed[-1]["data"]["sequence"]
    report = json.loads((research / "reports" / str(seq) / "report.json").read_text())
    schedule = report["identity"]["param_schedule"]
    assert schedule and schedule[0][0] == "2006-02-01"
    assert schedule[0][1]["lookback_sessions"]
