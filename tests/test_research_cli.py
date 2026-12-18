"""Step 5 tests: the backtest CLI (T50, T57), the ledger (T56), the guard (T52).

The simplified data path (addendum 2026-12-10): the guard binds hashes, not git. The
fixtures still use a temp git repo only to set up the committed authorization files.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path
from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, NamedTuple, NoReturn

import pytest

import trada_fetch
from trada.cli import main
from trada.clock import FixedClock
from trada.prereg import load_registration
from trada.research import runner
from trada.research.ledger import init_ledger, Ledger, LedgerError

from tests.support.backtest import calendar
from tests.support.fetch_env import _fetch_env, _field_evidence, _SyntheticSource, CUTOFF, NOW
from tests.support.fetch_env import _capture
from tests.support.isolation import isolate


REPO = Path(__file__).resolve().parent.parent


CONFIG = REPO / "config" / "trada.toml"


PREREG = REPO / "prereg" / "base-trend-001.toml"


CAL = calendar()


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
                 "--synthetic", str(fixture), "--start", "2007-01-03", "--end", "2008-06-30",
                 "--variant", "1"])
    out = capsys.readouterr().out
    assert code == 0
    assert "SYNTHETIC DATA" in out
    assert "SPY buy-and-hold" in out
    assert "not a certificate" in out


def test_t50_synthetic_all_variants(tmp_path, capsys):
    fixture = _fixture(tmp_path)
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--synthetic", str(fixture), "--start", "2007-01-03", "--end", "2008-06-30",
                 "--variant", "all"])
    out = capsys.readouterr().out
    assert code == 0
    assert "variant 6" in out
    assert "winner:" in out


def test_r20_synthetic_mid_month_start_runs(tmp_path, capsys):
    fixture = _fixture(tmp_path)
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(PREREG),
                 "--synthetic", str(fixture), "--start", "2007-01-10", "--end", "2008-06-30",
                 "--variant", "1"])
    out = capsys.readouterr().out
    assert code == 0, out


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
    lines = ledger.path.read_text().splitlines()
    tampered = json.loads(lines[1])
    tampered["data"] = {"run": "tampered"}
    lines[1] = json.dumps(tampered)
    ledger.path.write_text("\n".join(lines) + "\n")
    ok2, _ = ledger.verify()
    assert not ok2


def test_ledger_append_refuses_missing_final_newline(tmp_path):
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    ledger = Ledger(tmp_path, clock)
    unterminated = ledger.path.read_bytes().removesuffix(b"\n")
    ledger.path.write_bytes(unterminated)
    assert ledger.verify()[0]

    with pytest.raises(LedgerError):
        ledger.append("fetch", {})
    assert ledger.path.read_bytes() == unterminated


@pytest.mark.parametrize("kind", ["invalid_timestamp", "partial_json"])
def test_ledger_append_refuses_missing_final_newline_before_reading_records(
    tmp_path: Path,
    kind: str,
) -> None:
    from trada.canonical import canonical_dumps
    from trada.journal import record_hash

    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    ledger = Ledger(tmp_path, clock)

    if kind == "invalid_timestamp":
        sentinel = "2026-12-09T12:34:56"
        record = json.loads(ledger.path.read_text(encoding="utf-8").strip())
        record["ts"] = sentinel
        record["hash"] = record_hash(record)
        unterminated = canonical_dumps(record).encode("utf-8")
        ledger.path.write_bytes(unterminated)
        assert ledger.verify() == (True, "")
    else:
        sentinel = "PARTIAL-SENTINEL"
        base = ledger.path.read_bytes()
        unterminated = base + f'{{"v":1,"seq":2,"data":{{"sentinel":"{sentinel}"'.encode("utf-8")
        ledger.path.write_bytes(unterminated)

    with pytest.raises(LedgerError) as exc_info:
        ledger.append("fetch", {})

    message = str(exc_info.value)
    assert "newline" in message
    assert sentinel not in message
    assert str(ledger.path) not in message
    assert ledger.path.read_bytes() == unterminated


def test_failed_first_append_leaves_ledger_absent(tmp_path: Path) -> None:
    class FailingClock:
        def now(self) -> NoReturn:
            raise RuntimeError("clock unavailable")

        def sleep(self, seconds: float) -> None:
            return None

    ledger_path = tmp_path / "ledger" / "run-ledger.jsonl"
    with pytest.raises(RuntimeError, match="clock unavailable"):
        init_ledger(tmp_path, FailingClock(), "base-trend-001", "sha256:reg")
    assert not ledger_path.exists()

    record = init_ledger(tmp_path, FixedClock(NOW), "base-trend-001", "sha256:reg")
    assert record["type"] == "genesis"
    assert Ledger(tmp_path, FixedClock(NOW)).verify() == (True, "")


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
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    result = authorize_real_run(prereg_dir=repo / "prereg", registration_id="base-trend-001", limits=limits,
                                sizing_config=None, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=tmp_path / "research",
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert not result.ok
    assert result.errors


def _bounded_bars(p):
    """Synthetic training bars: the 9 funds from 2005-01-03 and SHV from 2007-01-11."""
    from trada.data.synthetic import build_synthetic_history
    symbols = list(p.symbols) + [p.risk_free_proxy]
    fixture = {"schema": "trada/synthetic/1", "seed": 3, "symbols": symbols,
               "base_price": "100", "drift_bps": "2", "vol_bps": "50"}
    hist = build_synthetic_history(fixture, CAL, start=date(2005, 1, 3), end=date(2011, 2, 1))
    bars = {s: hist.bars_of(s) for s in p.symbols}
    # A literal historical date, not a new implementation constant, so the fixture also
    # loads against an older head (review 6). SHV's first trading session is 2007-01-11
    # (item 16); the fetch still requests from the inception 2007-01-05.
    bars[p.risk_free_proxy] = tuple(b for b in hist.bars_of(p.risk_free_proxy)
                                    if b.day >= date(2007, 1, 11))
    return bars


def _complete_scenario(tmp_path):
    """A temp repo with the approval, build and vintage authorization files, a verified
    bounded snapshot with its report beside it, and a ledger with a vintage_accepted
    record. The guard binds hashes; no git proof is required."""
    import hashlib
    import shutil
    from trada.canonical import canonical_dumps, hash_canonical
    from trada.config import SizingConfig, load_limits
    from trada.data.cache import GenerationMeta, write_generation, generation_digest
    from trada.research.guard import settings_digest, source_tree_digest
    from trada.prereg import load_registration
    import trada
    repo = tmp_path / "repo"
    (repo / "prereg").mkdir(parents=True)
    for name in ("base-trend-001.toml", "base-trend-001.evidence.md", "base-trend-001.resolutions.toml"):
        (repo / "prereg" / name).write_bytes((REPO / "prereg" / name).read_bytes())
    shutil.copytree(REPO / "config", repo / "config")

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
    commit("approval")

    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    package_dir = Path(trada.__file__).resolve().parent
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    (repo / "prereg" / "base-trend-001.build.toml").write_text(
        'schema = "trada/prereg-build/1"\nregistration = "base-trend-001"\n'
        f'code_commit = "{proposal}"\n'
        f'source_tree_digest = "{source_tree_digest(package_dir)}"\n'
        f'settings_digest = "{settings_digest(p, limits, sizing)}"\n'
        'review_references = ["qa"]\nauthorized_by = "irbux"\nauthorized_on = "2026-12-09"\n')
    commit("build")

    research = tmp_path / "research"
    cache = tmp_path / "cache"
    bars = _bounded_bars(p)
    meta = GenerationMeta("eodhd", p.data_plan, "2026-12-08", "2026-12-09T00:00:00Z",
                          "2011-02-01", "XNYS", 1, CAL.sha256)
    write_generation(cache, "g1", meta, bars=bars)
    snap = research / "snapshots" / "vintage-1"
    snap.mkdir(parents=True)
    gen = cache / "v1" / "eodhd" / "generations" / "g1"
    shutil.copytree(gen / "bars", snap / "bars")
    shutil.copytree(gen / "events", snap / "events")
    cal_path = Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"
    shutil.copy(cal_path, snap / "calendar.json")
    snap_manifest = json.loads((gen / "manifest.json").read_text("utf-8"))
    snap_manifest["scope"] = "train-1"
    snap_manifest["cutoff_session"] = "2011-02-01"
    snap_manifest["generation_id"] = "vintage-1"
    snap_manifest["generation_digest"] = generation_digest(snap_manifest)
    (snap / "manifest.json").write_text(json.dumps(snap_manifest, sort_keys=True, indent=1), encoding="utf-8")
    snap_digest = hash_canonical({"generation_digest": snap_manifest["generation_digest"],
                                  "calendar_sha256": CAL.sha256})
    # The acceptance report lives beside the snapshot (item 4). It names the approved
    # registration the run uses (ruling L-5) and the data-vendor hosts (ruling L-4).
    acceptance = {"schema": "trada/acceptance/2", "passing": True, "scope": "train-1",
                  "vintage": 1, "snapshot_digest": snap_digest,
                  "registration": {"id": p.id, "sha256": p.sha256},
                  "vendor_hosts": ["eodhd.com"],
                  "supplies": [], "corrections": [],
                  "visible_issues": [], "visible_count": 0}
    (snap / "report.json").write_text(canonical_dumps(acceptance), encoding="utf-8")
    acc_digest = hash_canonical(acceptance)

    clock = FixedClock(NOW)
    genesis = init_ledger(research, clock, p.id, p.sha256)
    ledger = Ledger(research, clock)
    ledger.append("vintage_accepted", {"number": 1, "snapshot_digest": snap_digest,
                                       "acceptance_report_digest": acc_digest, "scope": "train-1"})
    (repo / "prereg" / "base-trend-001.vintages.toml").write_text(
        'schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
        '[[entry]]\nnumber = 1\n'
        f'snapshot_digest = "{snap_digest}"\nsource = "eodhd"\nplan = "{p.data_plan}"\n'
        'schema = "trada/price-cache/1"\nretrieval_time = "2026-12-09T00:00:00Z"\n'
        f'calendar_hash = "{CAL.sha256}"\nscope = "train-1"\n'
        f'ledger_identity = "{genesis["hash"]}"\nacceptance_report_digest = "{acc_digest}"\n'
        'accepted_by = "irbux"\naccepted_on = "2026-12-09"\nreason = "first vintage"\npredecessor = 0\n')
    commit("vintage")
    return repo, research, p


def _provenance(monkeypatch, repo):
    """Record the image code commit for the run identity. The guard binds hashes, not a
    checkout, so no read-only mount or fixed path is needed (addendum)."""
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    return head


def test_t52_guard_passes_complete_scenario(tmp_path, monkeypatch):
    from trada.config import load_limits
    from trada.research.guard import authorize_real_run
    import trada
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    from trada.config import SizingConfig
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    result = authorize_real_run(prereg_dir=repo / "prereg", registration_id="base-trend-001", limits=limits,
                                sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research,
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert result.ok, result.errors


def test_t77_real_window_has_no_later_rows(tmp_path, monkeypatch):
    import csv
    import trada
    from trada.config import SizingConfig, load_limits
    from trada.research.guard import authorize_real_run
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    sizing = SizingConfig(p.sizing.headroom, p.sizing.rebalance_band, p.sizing.min_order_notional_usd,
                          p.sizing.share_mode, p.sizing.quantity_step)
    result = authorize_real_run(prereg_dir=repo / "prereg", registration_id="base-trend-001", limits=limits,
                                sizing_config=sizing, allowed_symbols=limits.allowed_symbols,
                                calendar=CAL, research_dir=research,
                                package_dir=Path(trada.__file__).resolve().parent,
                                window="train-1", pair=(1, 0))
    assert result.ok, result.errors
    for symbol in result.history.symbols:
        assert all(b.day <= date(2011, 2, 1) for b in result.history.bars_of(symbol))


@pytest.mark.parametrize("stage", ["start", "completion", "failure"])
def test_guarded_backtest_refuses_missing_final_newline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
) -> None:
    from trada.backtest.engine import BacktestError
    from trada.models import ExitCode
    from trada.research import runner

    repo, research, _ = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    ledger = Ledger(research, FixedClock(NOW))

    def strip_final_newline() -> bytes:
        raw = ledger.path.read_bytes()
        assert raw.endswith(b"\n")
        unterminated = raw.removesuffix(b"\n")
        ledger.path.write_bytes(unterminated)
        assert ledger.verify() == (True, "")
        return unterminated

    expected_bytes: bytes | None = None
    if stage == "start":
        expected_bytes = strip_final_newline()
    else:
        real_run_real_window = runner.run_real_window

        def run_with_late_strip(*args: object, **kwargs: object) -> object:
            nonlocal expected_bytes
            expected_bytes = strip_final_newline()
            if stage == "failure":
                raise BacktestError("synthetic engine error")
            return real_run_real_window(*args, **kwargs)

        monkeypatch.setattr(runner, "run_real_window", run_with_late_strip)

    code = main([
        "--config", str(repo / "config" / "trada.toml"),
        "backtest", "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
        "--window", "train-1", "--variant", "1",
    ])
    out, err = capsys.readouterr()

    assert expected_bytes is not None
    assert code == int(ExitCode.USAGE), (stage, code, out, err)
    assert ledger.path.read_bytes() == expected_bytes
    assert ledger.verify() == (True, "")
    assert "refused:" in err and "newline" in err
    head = ledger.head()
    assert head is not None
    for forbidden in (str(research), "run-ledger.jsonl", str(head["hash"])):
        assert forbidden not in out + err, (stage, forbidden, out, err)

    verify_code = main(["research", "verify"])
    capsys.readouterr()
    expected_verify = int(ExitCode.OK) if stage == "start" else int(ExitCode.JOURNAL_INVALID)
    assert verify_code == expected_verify
    if stage == "start":
        assert not (research / "reports").exists()
        assert [r["type"] for r in ledger.records()] == ["genesis", "vintage_accepted"]
    else:
        assert [r["type"] for r in ledger.records()] == [
            "genesis", "vintage_accepted", "run_started",
        ]


def test_real_all_reports_the_selection(tmp_path, monkeypatch, capsys):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "all", "--json"])
    out = capsys.readouterr().out
    assert code == 0, out
    lines = [l for l in out.splitlines() if l.strip()]
    selection = json.loads(lines[-1])["selection"]
    assert selection["baseline_pair"] == [1, 0]
    assert len(selection["variants"]) == 6
    assert "winner" in selection and "cannot_certify" in selection
    assert all("eligible" in v and "score" in v for v in selection["variants"])


class TextRun(NamedTuple):
    """The exit code, stdout, stderr and ledger records of one text-mode run."""

    code: int
    out: str
    err: str
    records: tuple[Mapping[str, Any], ...]


@pytest.fixture(scope="module")
def all_variants_text_run(tmp_path_factory: pytest.TempPathFactory) -> TextRun:
    """train-1 with --variant all and text output on the complete scenario. Tests that
    read it must carry ``@pytest.mark.xdist_group("all-variants-text-run")``."""
    with pytest.MonkeyPatch.context() as mp:
        isolate(mp)
        repo, research, p = _complete_scenario(tmp_path_factory.mktemp("all-variants-text"))
        _provenance(mp, repo)
        mp.chdir(repo)
        mp.setenv("TRADA_RESEARCH_DIR", str(research))
        code, out, err = _capture(main, ["--config", str(CONFIG), "backtest",
                                         "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                                         "--window", "train-1", "--variant", "all"])
        records = tuple(MappingProxyType(r) for r in Ledger(research, FixedClock(NOW)).records())
        return TextRun(code, out, err, records)


@pytest.mark.xdist_group("all-variants-text-run")
def test_real_all_text_prints_the_winner(all_variants_text_run):
    run = all_variants_text_run
    assert run.code == 0, run.err
    # The selection must be on stdout: a user who saves stdout keeps the winner.
    assert "selection: baseline pair (1, 0)" in run.out, run.err
    assert "winner:" in run.out, run.err


def _commit(repo, msg):
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-qm", msg], cwd=repo, check=True, capture_output=True)
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()


def _entry_block(out: str) -> str:
    block = out[out.index("[[entry]]"):]
    return (block.replace('accepted_by = "<owner>"', 'accepted_by = "irbux"')
            .replace('accepted_on = "<YYYY-MM-DD>"', 'accepted_on = "2026-12-09"')
            .replace('reason = "<owner reason>"', 'reason = "owner acceptance"'))


def _provenance_at_head(monkeypatch, repo):
    head = _commit_head(repo)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    return head


def _commit_head(repo):
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()


def _guarded_all(monkeypatch, repo, research, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "all", "--json"])
    out = capsys.readouterr().out
    assert code == 0, out
    return json.loads(out)


def test_end_to_end_handoff_two_vintages_and_failed_snapshot(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    src = _SyntheticSource(p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))

    # Vintage 1: fetch, preview check, snapshot, owner commit, guarded run.
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    out = capsys.readouterr().out
    header = 'schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
    (repo / "prereg" / "base-trend-001.vintages.toml").write_text(header + _entry_block(out))
    _commit(repo, "vintage 1")
    _provenance_at_head(monkeypatch, repo)
    doc = _guarded_all(monkeypatch, repo, research, capsys)
    assert len(doc["results"]) == 6
    assert doc["selection"]["winner"] is not None
    assert all(r["vintage"] == 1 for r in doc["results"])
    ident = doc["results"][0]["identity"]
    assert ident["series_sources"]["SHV"] == "eodhd"
    assert ident["risk_free_train1_convention"] == "rate_zero_before_proxy_inception"

    # A failed snapshot on bad data: a training spike is an unresolved flag, so the
    # snapshot refuses and writes no vintage (item 4).
    bad = _SyntheticSource(p, spike_day=date(2006, 1, 10))
    assert trada_fetch.main("bars", source_obj=bad) == 0
    capsys.readouterr()
    assert trada_fetch.main("snapshot", source_obj=bad) == 64
    assert not (research / "snapshots" / "vintage-2").exists()

    # Vintage 2: a clean new generation, a second accepted snapshot, owner commit, run.
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    out = capsys.readouterr().out
    vfile = repo / "prereg" / "base-trend-001.vintages.toml"
    vfile.write_text(vfile.read_text() + _entry_block(out))
    _commit(repo, "vintage 2")
    _provenance_at_head(monkeypatch, repo)
    doc2 = _guarded_all(monkeypatch, repo, research, capsys)
    assert all(r["vintage"] == 2 for r in doc2["results"])
    ledger = Ledger(research, FixedClock(NOW))
    accepted = [r["data"]["number"] for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert accepted == [1, 2]


def test_programmatic_real_window_is_unlabeled(tmp_path):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    from trada.config import load_limits
    from trada.data.bars import History
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    fake = _SyntheticSource(p)
    hist = History(calendar=runner.load_default_calendar(), start=p.history_start,
                   bars={s: fake.fetch_bars(s, p.history_start, CUTOFF)
                         for s in (*p.symbols, p.risk_free_proxy)})
    doc, _ = runner.run_real_window(p, limits, p.sizing, hist.calendar, history=hist, variant=1)
    assert doc["source"] != "eodhd"
    assert doc.get("real_data") is False


def test_real_cli_run_completes_and_records(tmp_path, monkeypatch, capsys):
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
    from trada.canonical import hash_canonical
    assert hash_canonical(report) == completed[-1]["data"]["report_digest"]
    assert main(["research", "verify"]) == 0


@pytest.mark.xdist_group("all-variants-text-run")
def test_real_cli_all_runs_six_variants(all_variants_text_run):
    run = all_variants_text_run
    assert run.code == 0, run.err
    started = [r for r in run.records if r["type"] == "run_started"]
    assert len(started) == 6
    assert sorted(r["data"]["variant"] for r in started) == [1, 2, 3, 4, 5, 6]


def test_real_cli_refuses_date_overrides(tmp_path, monkeypatch, capsys):
    repo, research, p = _complete_scenario(tmp_path)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest", "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--start", "2006-02-01", "--end", "2011-02-01"])
    capsys.readouterr()
    assert code == 64
