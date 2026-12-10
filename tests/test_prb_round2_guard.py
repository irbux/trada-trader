"""PR B round 2: guard image provenance and authorized-blob binding (re-review
finding 4). Every real-data run has a clean git checkout whose HEAD equals the image
TRADA_CODE_COMMIT; the working build/vintages bytes equal their authorizing committed
blobs; the approval, build and vintage are distinct ordered commits; and the ledger
vintage_accepted receipt matches the vintage snapshot and report.

Each bad-case test fails on the restored step-5 code (93c79c5), which had none of these
checks. The matching case is a control that passes on both.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from datetime import date
from pathlib import Path

import trada
from trada.clock import FixedClock
from trada.config import SizingConfig, load_limits
from trada.prereg import load_registration
from trada.research.guard import authorize_real_run, settings_digest, source_tree_digest
from trada.research.ledger import Ledger, init_ledger
from tests.support.backtest import calendar
from tests.test_research_cli import _complete_scenario, _provenance, REPO, NOW

CAL = calendar()
PKG = Path(trada.__file__).resolve().parent


def _sizing(p):
    return SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                        p.sizing.share_mode, p.sizing.quantity_step)


def _auth(repo, research, p, limits=None, sizing=None):
    if limits is None:
        limits, _ = load_limits(REPO / "config" / "limits.toml")
    if sizing is None:
        sizing = _sizing(p)
    return authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                              sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                              calendar=CAL, research_dir=research, package_dir=PKG,
                              window="train-1", pair=(1, 0))


def _commit(repo, msg):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True, capture_output=True)


def test_f4_matching_checkout_passes_provenance(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert result.ok, result.errors


def test_f4_missing_code_commit_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    # clean_env removes TRADA_CODE_COMMIT; the guard must refuse without it.
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("TRADA_CODE_COMMIT" in e for e in result.errors)


def test_f4_head_mismatch_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    monkeypatch.setenv("TRADA_CODE_COMMIT", "0" * 40)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("HEAD differs" in e for e in result.errors)


def test_f4_dirty_checkout_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    # An untracked file makes the checkout dirty without touching any frozen hash.
    (repo / "scratch.txt").write_text("dirty", encoding="utf-8")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("not clean" in e for e in result.errors)


def test_f4_uncommitted_build_blob_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    # An uncommitted working change differs from the committed bytes at HEAD (R-2).
    build = repo / "prereg" / "base-trend-001.build.toml"
    build.write_text(build.read_text() + "\n# tampered\n", encoding="utf-8")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("committed bytes at HEAD" in e for e in result.errors)


def test_f4_uncommitted_vintages_blob_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    vintages = repo / "prereg" / "base-trend-001.vintages.toml"
    vintages.write_text(vintages.read_text() + "\n# tampered\n", encoding="utf-8")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("committed bytes at HEAD" in e for e in result.errors)


def test_f4_vintage_receipt_must_match_the_vintage(tmp_path, monkeypatch):
    repo, research0, p = _complete_scenario(tmp_path)
    # A fresh research folder with the same snapshot and acceptance, but a ledger
    # vintage_accepted receipt whose digests do not match the vintage entry.
    research = tmp_path / "research2"
    shutil.copytree(research0 / "snapshots", research / "snapshots")
    shutil.copytree(research0 / "acceptance", research / "acceptance")
    clock = FixedClock(NOW)
    init_ledger(research, clock, p.id, p.sha256)
    Ledger(research, clock).append("vintage_accepted", {
        "number": 1, "snapshot_digest": "sha256:wrong", "acceptance_report_digest": "sha256:wrong"})
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("receipt does not match" in e for e in result.errors)


def test_f4_build_must_be_a_distinct_commit(tmp_path, monkeypatch):
    # The approval and the build land in ONE commit: the build is not a distinct
    # authorization after the approval (finding 4 / R5).
    repo0, research, p = _complete_scenario(tmp_path)
    repo = tmp_path / "repo2"
    (repo / "prereg").mkdir(parents=True)
    for name in ("base-trend-001.toml", "base-trend-001.evidence.md", "base-trend-001.resolutions.toml"):
        (repo / "prereg" / name).write_bytes((REPO / "prereg" / name).read_bytes())

    def git(*args):
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)

    def commit(msg):
        git("add", "-A")
        git("commit", "-qm", msg)
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                              text=True, check=True).stdout.strip()

    git("init", "-q")
    git("config", "user.email", "t@example.com")
    git("config", "user.name", "T")
    proposal = commit("proposal")

    def sha(name):
        return hashlib.sha256((repo / "prereg" / name).read_bytes()).hexdigest()

    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = _sizing(p)
    (repo / "prereg" / "base-trend-001.approval.toml").write_text(
        'schema = "trada/prereg-approval/1"\nregistration = "base-trend-001"\n'
        f'proposal_commit = "{proposal}"\n'
        f'registration_sha256 = "{sha("base-trend-001.toml")}"\n'
        f'evidence_sha256 = "{sha("base-trend-001.evidence.md")}"\n'
        f'resolutions_initial_sha256 = "{sha("base-trend-001.resolutions.toml")}"\n'
        'approved_by = "irbux"\napproved_on = "2026-12-09"\ngate = "test"\n')
    (repo / "prereg" / "base-trend-001.build.toml").write_text(
        'schema = "trada/prereg-build/1"\nregistration = "base-trend-001"\n'
        f'code_commit = "{proposal}"\n'
        f'source_tree_digest = "{source_tree_digest(PKG)}"\n'
        f'settings_digest = "{settings_digest(p, limits, sizing)}"\n'
        'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-09"\n')
    commit("approval and build together")  # one commit adds both files
    # The vintage entry references the shared research snapshot and ledger identity.
    shutil.copy(repo0 / "prereg" / "base-trend-001.vintages.toml",
                repo / "prereg" / "base-trend-001.vintages.toml")
    commit("vintage")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p, limits=limits, sizing=sizing)
    assert not result.ok
    assert any("distinct commit after the approval" in e for e in result.errors)


def test_sme6_guard_refuses_a_full_scope_vintage_without_runner_frozen(tmp_path, monkeypatch):
    # Before a runner_frozen record the guard refuses any vintage whose scope is not
    # train-1 (SME 6). PR B has no promotion command.
    repo, research, p = _complete_scenario(tmp_path)
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    vf.write_text(vf.read_text().replace('scope = "train-1"', 'scope = "full"'), encoding="utf-8")
    _commit(repo, "full scope vintage")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("runner_frozen" in e for e in result.errors)


def test_r1_zero_tracked_package_files_at_head_fails(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    # Remove the package files from HEAD: the running package has no committed source.
    subprocess.run(["git", "rm", "-r", "-q", "--cached", "src"], cwd=repo, check=True,
                   capture_output=True)
    subprocess.run(["git", "commit", "-qm", "drop src"], cwd=repo, check=True, capture_output=True)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("zero tracked package files" in e for e in result.errors)


def test_r1_writable_checkout_fails(tmp_path, monkeypatch):
    import os
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    os.chmod(repo, 0o755)  # a writable mount is not the read-only deploy checkout
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("read-only mount" in e for e in result.errors)


def test_r11_guard_refuses_a_stress_pair(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    result = authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                                sizing_config=_sizing(p), allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research, package_dir=PKG,
                                window="train-1", pair=(2, 0))
    assert not result.ok
    assert any("pair (1, 0)" in e for e in result.errors)


def test_r11_guard_refuses_a_non_train1_window(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    result = authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                                sizing_config=_sizing(p), allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research, package_dir=PKG,
                                window="oos-1", pair=(1, 0))
    assert not result.ok
    assert any("train-1 window" in e for e in result.errors)


def test_r8_guard_returns_a_verified_history(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert result.ok, result.errors
    # The guard returns one immutable History built from the hashed bytes (R-8).
    assert result.history is not None
    assert set(result.history.symbols) == set(p.symbols)
    assert all(b.day <= date(2011, 2, 1) for s in result.history.symbols
               for b in result.history.bars_of(s))