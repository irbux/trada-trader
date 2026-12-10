"""Regression tests for PR #6 review round 1 (guard, ledger, CLI, fetch).

Each test fails on commit 47e0186 and passes after the fix.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import trada_fetch
from trada_fetch.source import EodhdSource, FakeOpener, SourceError
from trada.cli import main
from trada.clock import FixedClock
from trada.research.ledger import Ledger, init_ledger
from tests.support.backtest import D, calendar
from tests.test_research_cli import _complete_scenario, _git_repo, _provenance, REPO, CONFIG, PREREG, NOW

CAL = calendar()


def test_r3_guard_returns_the_authorized_registration(tmp_path, monkeypatch):
    from trada.config import SizingConfig, load_limits
    from trada.research.guard import authorize_real_run
    import trada
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    result = authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                                sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research,
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert result.ok, result.errors
    assert result.registration is not None
    assert result.registration.sha256 == p.sha256
    assert result.files  # the verified manifest file set is bound to the run


def test_r4_guard_refuses_a_tampered_snapshot_file(tmp_path, monkeypatch):
    from trada.config import SizingConfig, load_limits
    from trada.research.guard import authorize_real_run
    import trada
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    # Append one byte to a listed bar file: the file digest no longer matches.
    bar_file = research / "snapshots" / "vintage-1" / "bars" / "SPY.csv"
    bar_file.write_bytes(bar_file.read_bytes() + b"\n")
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    result = authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                                sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research,
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert not result.ok
    assert any("digest" in e for e in result.errors)


def test_r5_guard_refuses_changed_effective_settings(tmp_path, monkeypatch):
    from trada.config import SizingConfig, load_limits
    from trada.research.guard import authorize_real_run
    import trada
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    stricter = D("0.06")
    object.__setattr__(limits, "buy_reserve", stricter)
    result = authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                                sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research,
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert not result.ok


def test_r18_guard_accepts_a_valid_resolution_addition(tmp_path, monkeypatch):
    from trada.config import SizingConfig, load_limits
    from trada.research.guard import authorize_real_run
    import trada
    repo, research, p = _complete_scenario(tmp_path)
    # Append a valid resolution entry; the frozen initial bytes stay a prefix (R18).
    # The addition is committed: a real run needs a clean checkout (finding 4 / R18).
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text() +
                   '\n[[entry]]\nkind = "confirm_reported_value"\nrecord_digest = "sha256:rec"\n'
                   'independent_source = "vendor"\nreviewer = "qa"\nreplacement_digest = "sha256:rep"\n'
                   'author = "irbux"\n', encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", "resolution"], cwd=repo, check=True, capture_output=True)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    result = authorize_real_run(repo_dir=repo, prereg_dir=repo / "prereg", limits=limits,
                                sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research,
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert result.ok, result.errors


def test_r17_ledger_verify_refuses_empty_and_finds_orphan_reports(tmp_path):
    clock = FixedClock(NOW)
    ledger = Ledger(tmp_path, clock)
    ok, _ = ledger.verify()
    assert not ok  # an empty chain is refused
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    # An orphan report with no run_completed record fails the report check.
    orphan = tmp_path / "reports" / "99"
    orphan.mkdir(parents=True)
    (orphan / "report.json").write_text(json.dumps({"schema": "trada/backtest-report/1"}))
    ok2, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok2 and "orphan" in detail


def test_r9_s11_r10_real_cli_run_completes_and_records(tmp_path, monkeypatch, capsys):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "4"])
    out = capsys.readouterr().out
    assert code == 0, out
    ledger = Ledger(research, FixedClock(NOW))
    types = [r["type"] for r in ledger.records()]
    assert "run_started" in types and "run_completed" in types
    completed = [r for r in ledger.records() if r["type"] == "run_completed"]
    seq = completed[-1]["data"]["sequence"]
    report_path = research / "reports" / str(seq) / "report.json"
    assert report_path.is_file()
    report = json.loads(report_path.read_text())
    assert report["variant"] == 4
    assert report["vintage"] == 1
    assert "snapshot_digest" in report and "retrieval_time" in report
    # The persisted report digest matches the ledger receipt.
    from trada.canonical import hash_canonical
    assert hash_canonical(report) == completed[-1]["data"]["report_digest"]
    # research verify passes with the report present.
    assert main(["research", "verify"]) == 0


def test_r10_real_cli_all_runs_six_variants(tmp_path, monkeypatch, capsys):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "all"])
    capsys.readouterr()
    assert code == 0
    ledger = Ledger(research, FixedClock(NOW))
    started = [r for r in ledger.records() if r["type"] == "run_started"]
    assert len(started) == 6
    assert sorted(r["data"]["variant"] for r in started) == [1, 2, 3, 4, 5, 6]


def test_r10_real_cli_refuses_date_overrides(tmp_path, monkeypatch, capsys):
    repo, research, p = _complete_scenario(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--start", "2006-02-01", "--end", "2011-02-01"])
    capsys.readouterr()
    assert code == 64


class _FakeSource:
    name = "eodhd"
    data_host = "eodhd.com"

    def __init__(self, symbols):
        self.symbols = symbols

    def fetch_bars(self, symbol, start, end):
        from trada.data.bars import regular_bar
        days = CAL.sessions_between(start, end)
        return tuple(regular_bar(d, D(100), D(101), D(99), D(100), D(1000), D(100)) for d in days)

    def fetch_events(self, symbol, start, end):
        return (), ()


def _fetch_env(tmp_path, monkeypatch, *, with_build=True, with_ledger=True):
    """A temp git repo with a committed proposal, approval (2) and reviewed build (3),
    plus a ledger whose genesis matches the registration (finding 1 / SME 6)."""
    import hashlib
    import subprocess
    import uuid
    import trada
    from trada.config import SizingConfig, load_limits
    from trada.prereg import load_registration
    from trada.research.guard import settings_digest, source_tree_digest
    base = tmp_path / uuid.uuid4().hex
    repo = base / "repo"
    (repo / "prereg").mkdir(parents=True)
    for name in ("base-trend-001.toml", "base-trend-001.evidence.md", "base-trend-001.resolutions.toml"):
        (repo / "prereg" / name).write_bytes((REPO / "prereg" / name).read_bytes())
    import shutil
    shutil.copytree(REPO / "config", repo / "config")  # R-2: the fetch prereq reads the settings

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

    (repo / "prereg" / "base-trend-001.approval.toml").write_text(
        'schema = "trada/prereg-approval/1"\nregistration = "base-trend-001"\n'
        f'proposal_commit = "{proposal}"\n'
        f'registration_sha256 = "{sha("base-trend-001.toml")}"\n'
        f'evidence_sha256 = "{sha("base-trend-001.evidence.md")}"\n'
        f'resolutions_initial_sha256 = "{sha("base-trend-001.resolutions.toml")}"\n'
        'approved_by = "irbux"\napproved_on = "2026-12-09"\ngate = "test"\n')
    commit("approval")  # commit 2

    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    package_dir = Path(trada.__file__).resolve().parent
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    if with_build:
        (repo / "prereg" / "base-trend-001.build.toml").write_text(
            'schema = "trada/prereg-build/1"\nregistration = "base-trend-001"\n'
            f'code_commit = "{proposal}"\n'
            f'source_tree_digest = "{source_tree_digest(package_dir)}"\n'
            f'settings_digest = "{settings_digest(p, limits, sizing)}"\n'
            'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-09"\n')
        commit("build")  # commit 3
    research = base / "research"
    research.mkdir()
    if with_ledger:
        init_ledger(research, FixedClock(NOW), p.id, p.sha256)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    monkeypatch.setenv("TRADA_PREREG_DIR", str(repo / "prereg"))
    monkeypatch.setenv("TRADA_CACHE_DIR", str(base / "cache"))
    return repo, research


class _SyntheticSource:
    """A fake vendor source backed by the registered synthetic walk over the whole
    registered span, so a delivery can pass the registered coverage check."""
    name = "eodhd"
    data_host = "eodhd.com"

    def __init__(self, prereg, *, spike_day=None, spike_price=D(1000)):
        from trada.data.synthetic import build_synthetic_history
        from trada.data.quality import SHV_INCEPTION
        self.risk_free = prereg.risk_free_proxy
        self.shv_start = SHV_INCEPTION
        symbols = list(prereg.symbols)
        if self.risk_free and self.risk_free not in symbols:
            symbols = symbols + [self.risk_free]
        fixture = {"schema": "trada/synthetic/1", "seed": 3, "symbols": symbols,
                   "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
        self.hist = build_synthetic_history(fixture, CAL, start=prereg.history_start,
                                            end=prereg.history_end)
        self.spike_day = spike_day
        self.spike_price = spike_price

    def fetch_bars(self, symbol, start, end):
        from trada.data.bars import regular_bar
        bars = [b for b in self.hist.bars_of(symbol) if start <= b.day <= end]
        # SHV exists only from its inception (R-6); the vendor returns no earlier bar.
        if symbol == self.risk_free:
            bars = [b for b in bars if b.day >= self.shv_start]
        if self.spike_day is not None and start <= self.spike_day <= end:
            bars = [regular_bar(b.day, self.spike_price, self.spike_price, self.spike_price,
                                self.spike_price, b.volume, self.spike_price)
                    if b.day == self.spike_day else b for b in bars]
        return tuple(bars)

    def fetch_events(self, symbol, start, end):
        return (), ()


def _field_evidence(research, prereg, *, fee=False, drop=None, range_start=None):
    """Write dated vendor field evidence + saved copies under acceptance/ (finding 2).
    ``fee`` reuses the fee schedule digest; ``drop`` omits a field; ``range_start``
    shortens the documented coverage."""
    import hashlib
    from trada.canonical import sha256_hex
    acc = research / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    fd = prereg.field_definitions
    fields = {}
    for name in ("open", "close", "volume"):
        if drop == name:
            continue
        copy = f"field-{name}.txt"
        body = f"vendor {name} definition: {fd[name]}".encode()
        (acc / copy).write_bytes(body)
        sha = hashlib.sha256(body).hexdigest()
        address = f"https://vendor.example/doc#{name}"
        if fee:
            sha = prereg.fees.document_sha256
            address = prereg.raw["fees"]["schedule"]
        fields[name] = {"address": address, "retrieved_on": "2026-12-08", "sha256": sha,
                        "copy": copy, "quoted": fd[name], "registered": fd[name]}
    evidence = {"schema": "trada/field-evidence/1",
                "range_start": range_start or prereg.history_start.isoformat(),
                "range_end": prereg.history_end.isoformat(),
                "close_form": fd["close_accepted_forms"][0], "fields": fields}
    path = research / "field-evidence.json"
    path.write_text(json.dumps(evidence), encoding="utf-8")
    return path


def _passing_fetch_env(tmp_path, monkeypatch, *, spike_day=None):
    """A fetch environment whose delivery passes the train-1 acceptance: the whole
    registered span and instruments, dated vendor field evidence, no visible issue."""
    from trada.prereg import load_registration
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    src = _SyntheticSource(p, spike_day=spike_day)
    evidence = _field_evidence(research, p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(evidence))
    return repo, research, src, p


def test_r7_s13_fetch_refuses_without_build_or_ledger_not_vintage(tmp_path, monkeypatch, capsys):
    import trada_fetch
    _fetch_env(tmp_path, monkeypatch, with_build=False)
    assert trada_fetch.main("bars", source_obj=_FakeSource(["SPY"])) == 64
    _fetch_env(tmp_path, monkeypatch, with_ledger=False)
    assert trada_fetch.main("bars", source_obj=_FakeSource(["SPY"])) == 64
    # With commit 2 + build + ledger but NO vintage, fetch is allowed (Q1).
    repo, research = _fetch_env(tmp_path, monkeypatch)
    code = trada_fetch.main("bars", source_obj=_FakeSource(["SPY"]),
                            start=date(2005, 1, 3), end=date(2005, 1, 10))
    capsys.readouterr()
    assert code == 0
    ledger = Ledger(research, FixedClock(NOW))
    assert any(r["type"] == "fetch" for r in ledger.records())


def test_r7_s13_fetch_check_and_snapshot_produce_artifacts(tmp_path, monkeypatch, capsys):
    import trada_fetch
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    report = json.loads((research / "acceptance" / "current" / "report.json").read_text())
    assert report["passing"] is True and report["generation_digest"]
    # The owner acceptance binds the checked generation to the numbered vintage (finding 3).
    assert (research / "snapshots" / "vintage-1" / "manifest.json").is_file()
    assert (research / "acceptance" / "vintage-1" / "report.json").is_file()
    ledger = Ledger(research, FixedClock(NOW))
    types = [r["type"] for r in ledger.records()]
    assert "acceptance_report" in types and "vintage_accepted" in types
    accepted = [r for r in ledger.records() if r["type"] == "vintage_accepted"][-1]
    assert accepted["data"]["number"] == 1 and accepted["data"]["scope"] == "train-1"


def test_r8_adapter_supplies_adjusted_close_splits_and_classes():
    from trada_fetch.source import EodhdSource, FakeOpener
    eod = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-04&fmt=json"
    div = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-04&fmt=json"
    spl = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-04&fmt=json"
    opener = FakeOpener({
        eod: json.dumps([{"date": "2005-01-03", "open": "100", "high": "101", "low": "99",
                          "close": "100", "adjusted_close": "95", "volume": "1000"},
                         {"date": "2005-01-04", "open": "", "high": "", "low": "", "close": "",
                          "volume": "0"}]).encode(),
        div: json.dumps([{"date": "2005-01-03", "value": "1", "unadjustedValue": "1",
                          "currency": "USD", "paymentDate": "2005-01-10",
                          "declarationDate": "2004-12-20"}]).encode(),
        spl: json.dumps([{"date": "2005-01-04", "split": "2/1"}]).encode(),
    })
    source = EodhdSource(opener)
    bars = source.fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 4))
    assert bars[0].vendor_adj_close == D(95)
    assert bars[0].bar_class == "regular"
    assert bars[1].bar_class == "no_trade"
    divs, splits = source.fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 4))
    assert splits and splits[0].factor == D(2)
    assert divs[0].announced_on == date(2004, 12, 20)


def test_r8_adapter_refuses_a_redirect_to_another_host():
    from trada_fetch.source import _CheckedRedirect
    from trada_fetch.source import SourceError
    handler = _CheckedRedirect("eodhd.com")
    with pytest.raises(SourceError):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/api/eod/AAA")


class _SpikeSource:
    """A fake source with one large later return flag (2011-03-01, after the seal)."""
    name = "eodhd"
    data_host = "eodhd.com"

    def __init__(self, symbols):
        self.symbols = symbols

    def fetch_bars(self, symbol, start, end):
        from trada.data.bars import regular_bar
        out = []
        for d in CAL.sessions_between(start, end):
            price = D(1000) if d == date(2011, 3, 1) else D(100)
            out.append(regular_bar(d, price, price, price, price, D(1000), D(100)))
        return tuple(out)

    def fetch_events(self, symbol, start, end):
        return (), ()


def test_r6_s12_t77_planted_later_flag_is_sealed_and_excluded(tmp_path, monkeypatch, capsys):
    import trada_fetch
    from trada.research.runner import read_snapshot
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch, spike_day=date(2011, 3, 1))
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    ledger = Ledger(research, FixedClock(NOW))
    types = [r["type"] for r in ledger.records()]
    # The later detail is a separate sealed artifact with its own ledger receipt.
    assert "sealed_detail" in types
    assert list((research / "sealed").iterdir())
    report = json.loads((research / "acceptance" / "current" / "report.json").read_text())
    assert report["later_sessions"] == "sealed"
    assert "sealed_count" not in report and "sealed_detail" not in report
    assert all(i["day"] is None or i["day"] <= "2011-02-01" for i in report["visible_issues"])
    sealed_rec = [r for r in ledger.records() if r["type"] == "sealed_detail"][-1]
    assert sealed_rec["data"]["digest"] == report["sealed_digest"]
    # The accepted train-1 snapshot is physically bounded: the planted later row is absent.
    snap = research / "snapshots" / "vintage-1"
    hist = read_snapshot(snap, CAL, cutoff=date(2011, 2, 1))
    assert all(b.day <= date(2011, 2, 1) for b in hist.bars_of("SPY"))
    assert not any(b.day == date(2011, 3, 1) for b in hist.bars_of("SPY"))
