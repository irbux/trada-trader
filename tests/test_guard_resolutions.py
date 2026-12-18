"""Guard checks on accepted reports and committed resolutions."""

import json
from decimal import Decimal
from pathlib import Path

import pytest

from trada.canonical import canonical_dumps, hash_canonical
from trada.cli import main
from trada.config import load_limits, SizingConfig
from trada.prereg import Prereg
from trada.research.guard import authorize_real_run, GuardResult

from tests import test_research_cli as cli
from tests.support import bt002
from tests.support.bt002 import _five_env, _supplies
from tests.support.fetch_env import (
    _append,
    _authorize,
    _CentCorrectSource,
    _correct_toml,
    _corrected_digest,
    _good_supply,
    _setup_correct,
    _setup_split,
    _snapshot,
    _two_copies,
)


def _guard(repo: Path, research: Path, registration: Prereg) -> GuardResult:
    limits, _ = load_limits(cli.REPO / "config/limits.toml")
    sizing = registration.sizing
    return authorize_real_run(
        prereg_dir=repo / "prereg",
        registration_id=registration.id,
        limits=limits,
        sizing_config=SizingConfig(
            sizing.headroom, sizing.rebalance_band, sizing.min_order_notional_usd,
            sizing.share_mode, sizing.quantity_step,
        ),
        allowed_symbols=limits.allowed_symbols,
        calendar=cli.CAL,
        research_dir=research,
        package_dir=bt002.PKG,
        window="train-1",
        pair=(1, 0),
    )


@pytest.mark.parametrize("case", ["legacy correction", "legacy supply", "five supplies"])
def test_remove_entries_after_acceptance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    if case == "five supplies":
        env, issues, events = _five_env(tmp_path, monkeypatch)
        repo, research, registration = env.repo, env.research, env.p
        path = repo / "prereg/base-trend-002.resolutions.toml"
        original = path.read_bytes()
        env.append(_supplies(env, issues, events))
        bt002.commit(repo, "Add five notices")
        bt002.accept(env)
    else:
        setup = _setup_correct if case == "legacy correction" else _setup_split
        options = {"source_cls": _CentCorrectSource} if case == "legacy correction" else {}
        repo, research, source, registration, issue, row = setup(tmp_path, monkeypatch, **options)
        path = repo / "prereg/base-trend-001.resolutions.toml"
        original = path.read_bytes()
        if case == "legacy correction":
            first, second = _two_copies(research, "23.34")
            _append(repo, _correct_toml(
                issue.record_digest, _corrected_digest(row, Decimal("23.34")),
                corrected_close="23.34", sha1=first, sha2=second,
            ))
        else:
            _good_supply(repo, research, issue, row)
        rc, out, err = _snapshot(source)
        assert rc == 0, err
        _authorize(repo, out)

    report = research / "snapshots/vintage-1/report.json"
    files = (report, path.with_name(f"{registration.id}.vintages.toml"), research / "ledger/run-ledger.jsonl")
    bound = [file.read_bytes() for file in files]
    if case == "legacy correction":
        assert any(i["check"] == 3 for i in json.loads(bound[0])["visible_issues"])
    accepted = path.read_bytes()
    assert _guard(repo, research, registration).ok
    path.write_bytes(original)
    bt002.commit(repo, "Remove entries")
    assert [file.read_bytes() for file in files] == bound
    result = _guard(repo, research, registration)
    assert not result.ok
    kind = "correct_fact" if case == "legacy correction" else "supply_missing_fact"
    assert any(f"no committed {kind}" in error for error in result.errors)
    if case == "legacy correction":
        assert any("close-to-close change" in error for error in result.errors)
    path.write_bytes(accepted)
    bt002.commit(repo, "Restore entries")
    assert _guard(repo, research, registration).ok


def test_invented_legacy_correction(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo, research, registration = cli._complete_scenario(tmp_path)
    cli._provenance(monkeypatch, repo)
    assert _guard(repo, research, registration).ok
    path = research / "snapshots/vintage-1/report.json"
    doc = json.loads(path.read_text())
    old = hash_canonical(doc)
    doc["corrections"] = [dict(
        record_digest="sha256:" + "a" * 64, replacement_digest="sha256:" + "f" * 64,
        field="close", symbol="SPY", day="2006-07-12", kind="correct_fact",
        old_close="99.00", new_close="100.00",
    )]
    path.write_text(canonical_dumps(doc))
    new = hash_canonical(doc)
    vintage = repo / "prereg/base-trend-001.vintages.toml"
    vintage.write_text(vintage.read_text().replace(old, new))
    bt002._rewrite_ledger(research / "ledger/run-ledger.jsonl", old, new)
    result = _guard(repo, research, registration)
    assert not result.ok
    assert any("no committed correct_fact" in error for error in result.errors)


@pytest.mark.parametrize("changed", ["replacement_digest", "record_digest", "entry_digest"])
def test_duplicate_supply(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    env, issues, events = _five_env(tmp_path, monkeypatch)
    env.append(_supplies(env, issues, events))
    bt002.commit(env.repo, "Add five notices")
    bt002.accept(env)
    assert bt002.guard(env).ok
    rows = env.report()["supplies"]
    duplicate = next(row.copy() for row in rows if row["ex_date"] == "2008-07-24")
    duplicate[changed] = "sha256:" + "f" * 64
    bt002.rewrite_report(env, lambda doc: doc["supplies"].insert(0, duplicate))
    result = bt002.guard(env)
    assert not result.ok
    assert any("duplicate supply" in error for error in result.errors)


@pytest.mark.parametrize("key", ["\ud800", "a\nextra line"])
def test_invalid_report_key_records_one_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    repo, research, _ = cli._complete_scenario(tmp_path)
    cli._provenance(monkeypatch, repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    report = research / "snapshots/vintage-1/report.json"
    report.write_text(json.dumps({**json.loads(report.read_text()), key: 1.25}))
    ledger = research / "ledger/run-ledger.jsonl"
    before = ledger.read_bytes().splitlines()
    rc, _, err = bt002.capture(main, [
        "--config", str(repo / "config/trada.toml"), "backtest",
        "--prereg", str(repo / "prereg/base-trend-001.toml"),
        "--window", "train-1", "--pair", "1,0",
    ])
    assert rc == 64
    assert "invalid acceptance report field" in err
    after = ledger.read_bytes().splitlines()
    assert len(after) == len(before) + 1
    assert json.loads(after[-1])["type"] == "run_failed"
    assert key not in err
    assert ascii(key)[1:-1] in err
