"""The guard of a real run: approved hashes, vintage receipt, resolutions and source checks."""

import shutil
import subprocess
from datetime import date
from pathlib import Path

import pytest

import trada
from trada.clock import FixedClock
from trada.config import load_limits, SizingConfig
from trada.prereg import load_registration
from trada.research.guard import authorize_real_run, settings_digest, source_tree_digest
from trada.research.ledger import init_ledger, Ledger

from tests.support.backtest import calendar, D
from tests.support.fetch_env import (
    _accepted,
    _bars,
    _delivery,
    _env,
    _guarded,
    _snapshot,
    NOW,
    REPO,
)
from tests.test_research_cli import _bounded_bars, _complete_scenario, _provenance, PREREG


CAL = calendar()


PKG = Path(trada.__file__).resolve().parent


def _sizing(p):
    return SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                        p.sizing.share_mode, p.sizing.quantity_step)


def _auth(repo, research, p, limits=None, sizing=None, window="train-1", pair=(1, 0)):
    from trada_fetch.source_url import validate_source_url
    if limits is None:
        limits, _ = load_limits(REPO / "config" / "limits.toml")
    if sizing is None:
        sizing = _sizing(p)
    return authorize_real_run(prereg_dir=repo / "prereg", registration_id="base-trend-001", limits=limits, sizing_config=sizing,
                              allowed_symbols=limits.allowed_symbols, calendar=CAL,
                              research_dir=research, package_dir=PKG, window=window, pair=pair,
                              source_url_validator=validate_source_url)


def _commit(repo, msg):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True, capture_output=True)


def test_matching_scenario_passes(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert result.ok, result.errors


def test_changed_registration_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    reg = repo / "prereg" / "base-trend-001.toml"
    reg.write_text(reg.read_text() + "\n# changed\n", encoding="utf-8")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("registration differs" in e for e in result.errors)


def test_changed_build_digest_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    build = repo / "prereg" / "base-trend-001.build.toml"
    build.write_text(build.read_text().replace(source_tree_digest(PKG), "sha256:" + "0" * 64),
                     encoding="utf-8")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("running source tree differs" in e for e in result.errors)


def test_vintage_receipt_must_match_the_vintage(tmp_path, monkeypatch):
    repo, research0, p = _complete_scenario(tmp_path)
    research = tmp_path / "research2"
    shutil.copytree(research0 / "snapshots", research / "snapshots")
    clock = FixedClock(NOW)
    init_ledger(research, clock, p.id, p.sha256)
    Ledger(research, clock).append("vintage_accepted", {
        "number": 1, "snapshot_digest": "sha256:wrong", "acceptance_report_digest": "sha256:wrong",
        "scope": "train-1"})
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("receipt does not match" in e for e in result.errors)


def test_full_scope_vintage_is_refused(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    vf.write_text(vf.read_text().replace('scope = "train-1"', 'scope = "full"'), encoding="utf-8")
    _commit(repo, "full scope vintage")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("train-1 vintage" in e for e in result.errors)


def test_guard_refuses_a_stress_pair(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p, pair=(2, 0))
    assert not result.ok
    assert any("pair (1, 0)" in e for e in result.errors)


def test_guard_refuses_a_non_train1_window(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p, window="oos-1")
    assert not result.ok
    assert any("train-1 window" in e for e in result.errors)


def test_guard_returns_a_verified_bounded_readonly_history(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert result.ok, result.errors
    assert result.history is not None
    assert set(result.history.symbols) == set(p.symbols) | {p.risk_free_proxy}
    assert all(b.day <= date(2011, 2, 1) for s in result.history.symbols
               for b in result.history.bars_of(s))
    # The shared verified input is read-only (review 11 / SME 8).
    with pytest.raises(TypeError):
        result.history.bars["SPY"] = ()


def test_guard_quality_requires_shv(tmp_path):
    from trada.research.guard import _quality_errors
    from trada.data.bars import History
    p = load_registration(PREREG)
    bars = dict(_bounded_bars(p))
    bars.pop(p.risk_free_proxy)  # a vintage with no SHV must not authorize (SME 5)
    hist = History(calendar=CAL, start=date(2005, 1, 3), bars=bars)
    errors = _quality_errors(hist, p, (), tmp_path)
    assert any("no history" in e for e in errors)


def test_guard_refuses_a_non_confirmation_kind(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text() +
                   '\n[[entry]]\nkind = "document_halt"\nrecord_digest = "sha256:rec"\n'
                   'independent_source = "https://issuer.example 2026-12-08 sha256:' + "0" * 64 + '"\n'
                   'reviewer = "qa"\nreplacement_digest = "sha256:rep"\nauthor = "irbux"\n',
                   encoding="utf-8")
    _commit(repo, "data-changing resolution")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("not applied in PR B" in e for e in result.errors)


def test_later_reviewed_build_does_not_invalidate_an_unchanged_vintage(tmp_path, monkeypatch):
    # review 12: a new reviewed build entry after the vintage must not refuse the
    # unchanged vintage on commit order. Each entry stands on its own digest.
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = _sizing(p)
    std = source_tree_digest(PKG)
    sd = settings_digest(p, limits, sizing)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    entry = (f'[[entry]]\ncode_commit = "{head}"\nsource_tree_digest = "{std}"\n'
             f'settings_digest = "{sd}"\nreview_references = ["qa2"]\n'
             'authorized_by = "irbux"\nauthorized_on = "2026-12-10"\n')
    (repo / "prereg" / "base-trend-001.build.toml").write_text(
        'schema = "trada/prereg-build/1"\nregistration = "base-trend-001"\n' + entry + entry)
    _commit(repo, "reviewed build update after the vintage")
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p, limits=limits, sizing=sizing)
    assert result.ok, result.errors


def test_build_file_supports_a_reviewed_update(tmp_path):
    from trada.prereg import load_build
    f = tmp_path / "build.toml"
    f.write_text(
        'schema = "trada/prereg-build/1"\nregistration = "base-trend-001"\n'
        '[[entry]]\ncode_commit = "aaa"\nsource_tree_digest = "sha256:1"\nsettings_digest = "sha256:2"\n'
        'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-08"\n'
        '[[entry]]\ncode_commit = "bbb"\nsource_tree_digest = "sha256:3"\nsettings_digest = "sha256:4"\n'
        'review_references = ["qa2"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-09"\n')
    assert load_build(f).code_commit == "bbb"


def test_printed_vintage_template_is_refused(tmp_path, monkeypatch, capsys):
    repo, research, p = _env(tmp_path, monkeypatch)
    rc, out, err = _bars(_delivery(p))
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_delivery(p))
    assert rc == 0, (rc, out, err)
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    # The printed template, unchanged: <owner>, <YYYY-MM-DD>, <owner reason>.
    vf.write_text('schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
                  + out[out.index("[[entry]]"):])
    _commit(repo, "template vintage")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "template" in e or "accepted_on" in e or "accepted_by" in e


def test_report_registration_must_match_the_run(tmp_path, monkeypatch, capsys):
    import trada_fetch.acceptance as acc
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    true_build = acc.build_acceptance_report

    def wrong_registration(*a, **kw):
        doc = true_build(*a, **kw)
        # Name another registration's hash. The report, the vintage entry and the ledger
        # receipt are all sealed over this same doc, so only the registration check catches it.
        doc["registration"] = {"id": doc["registration"]["id"], "sha256": "0" * 64}
        return doc

    monkeypatch.setattr(acc, "build_acceptance_report", wrong_registration)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "different registration" in e


def test_real_run_requires_the_image_commit(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    monkeypatch.delenv("TRADA_CODE_COMMIT", raising=False)
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "image commit" in e


APPROVED = "base-trend-001.toml"


def test_whitespace_owner_or_reason_is_refused(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    base = vf.read_text()
    for old, new in [('accepted_by = "irbux"', 'accepted_by = "   "'),
                     ('accepted_by = "irbux"', 'accepted_by = " <owner> "'),
                     ('reason = "owner acceptance"', 'reason = "   "')]:
        vf.write_text(base.replace(old, new))
        code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
        assert code == 64, (old, new, code, o, e)
        assert not books


def test_whitespace_image_commit_is_refused(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    monkeypatch.setenv("TRADA_CODE_COMMIT", "   ")
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "image commit" in e
    assert not books


def test_guard_returns_the_authorized_registration(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert result.ok, result.errors
    assert result.registration is not None
    assert result.registration.sha256 == p.sha256
    assert result.files


def test_guard_refuses_a_tampered_snapshot_file(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    bar_file = research / "snapshots" / "vintage-1" / "bars" / "SPY.csv"
    bar_file.write_bytes(bar_file.read_bytes() + b"\n")
    result = _auth(repo, research, p)
    assert not result.ok
    assert any("digest" in e for e in result.errors)


def test_guard_refuses_changed_effective_settings(tmp_path, monkeypatch):
    from trada.config import load_limits
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    object.__setattr__(limits, "buy_reserve", D("0.06"))
    result = _auth(repo, research, p, limits=limits)
    assert not result.ok


def test_guard_accepts_a_valid_confirmation_addition(tmp_path, monkeypatch):
    repo, research, p = _complete_scenario(tmp_path)
    # Append a confirm_reported_value entry; the frozen initial bytes stay a prefix.
    # It matches no flag, so it has no effect (T43) and does not break the guard.
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text() +
                   '\n[[entry]]\nkind = "confirm_reported_value"\nrecord_digest = "sha256:rec"\n'
                   'independent_source = "https://issuer.example 2026-12-08 sha256:' + "0" * 64 + '"\n'
                   'reviewer = "qa"\nreplacement_digest = "sha256:rep"\nauthor = "irbux"\n',
                   encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "resolution"], cwd=repo, check=True, capture_output=True)
    _provenance(monkeypatch, repo)
    result = _auth(repo, research, p)
    assert result.ok, result.errors
