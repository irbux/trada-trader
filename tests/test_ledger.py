"""The run ledger: verification of attempts, failures and completions."""

import json

from trada.cli import main
from trada.clock import FixedClock, SystemClock
from trada.prereg import load_registration
from trada.research.ledger import init_ledger, Ledger

from tests.support.fetch_env import _accepted, _delivery, _guarded, _refused_records, NOW, REPO
from tests.test_research_cli import _complete_scenario, _provenance, CONFIG


def test_completion_without_a_start_fails_verification(tmp_path):
    from datetime import datetime, timezone
    from trada.clock import FixedClock
    from trada.research.ledger import Ledger, init_ledger
    from trada.canonical import canonical_dumps, hash_canonical
    clock = FixedClock(datetime(2026, 12, 10, tzinfo=timezone.utc))
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    ledger = Ledger(tmp_path, clock)
    report = {"schema": "trada/backtest-report/1", "variant": 1}
    rdir = tmp_path / "reports" / "99"
    rdir.mkdir(parents=True)
    (rdir / "report.json").write_text(canonical_dumps(report))
    # A completion for start 99, which never happened, must fail (finding 17).
    ledger.append("run_completed", {"sequence": 99, "report_digest": hash_canonical(report)})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok and "no run_started" in detail


def test_verify_refuses_an_unfinished_attempt(tmp_path):
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    ledger = Ledger(tmp_path, clock)
    ledger.append("run_started", {"variant": 1})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok and "unfinished" in detail


def test_refused_real_run_is_recorded_as_failed(tmp_path, monkeypatch, capsys):
    # item 14: a refused real-run request is recorded as failed without a score when the
    # ledger is available.
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    bar_file = research / "snapshots" / "vintage-1" / "bars" / "SPY.csv"
    bar_file.write_bytes(bar_file.read_bytes() + b"\n")
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "1"])
    capsys.readouterr()
    assert code == 64
    ledger = Ledger(research, FixedClock(NOW))
    refused = [r for r in ledger.records() if r["type"] == "run_failed" and r["data"].get("refused")]
    assert refused and refused[-1]["data"]["sequence"] is None
    assert not any(r["type"] == "run_completed" for r in ledger.records())
    # The refused record does not break verification.
    ok, _ = ledger.verify_reports(research / "reports")
    assert ok


def test_ledger_refuses_two_failures_for_one_start(tmp_path):
    from trada.research.ledger import init_ledger
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha")
    ledger = Ledger(tmp_path, clock)
    start = ledger.append("run_started", {"variant": 1, "identity": {}})
    ledger.append("run_failed", {"sequence": start["seq"], "reason": "x"})
    ledger.append("run_failed", {"sequence": start["seq"], "reason": "y"})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok and "more than one run_failed" in detail


def test_ledger_refuses_two_completions_for_one_start(tmp_path):
    from trada.research.ledger import init_ledger
    from trada.canonical import hash_canonical, canonical_dumps
    clock = FixedClock(NOW)
    init_ledger(tmp_path, clock, "base-trend-001", "sha")
    ledger = Ledger(tmp_path, clock)
    start = ledger.append("run_started", {"variant": 1, "identity": {}})
    reports = tmp_path / "reports" / str(start["seq"])
    reports.mkdir(parents=True)
    report = {"result": 1}
    (reports / "report.json").write_text(canonical_dumps(report), encoding="utf-8")
    digest = hash_canonical(report)
    ledger.append("run_completed", {"sequence": start["seq"], "report_digest": digest})
    ledger.append("run_completed", {"sequence": start["seq"], "report_digest": digest})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok and "more than one run_completed" in detail


def test_preflight_refusals_record_one_failure_each(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    ledger = Ledger(research, SystemClock())
    cases = [("variant", {"variant": "7"}),
             ("pair", {"pair": "1.0"}),
             ("reg", {"reg": repo / "prereg" / "typo.toml"}),
             ("config", {"config": repo / "config" / "typo.toml"})]
    for tag, kw in cases:
        n = len(ledger.records())
        code, o, e, books = _guarded(repo, monkeypatch, capsys, **kw)
        assert code == 64, (tag, code, o, e)
        new = ledger.records()[n:]
        refused = [r for r in new if r["type"] == "run_failed" and r["data"].get("refused")]
        assert len(refused) == 1, (tag, [(r["type"], r["data"]) for r in new])
        assert refused[0]["data"].get("sequence") is None
        assert "variant" in refused[0]["data"] and "window" in refused[0]["data"]


APPROVED = "base-trend-001.toml"


def test_missing_pair_value_records_one_failure(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    monkeypatch.chdir(repo)
    code = main(["--config", str(repo / "config" / "trada.toml"), "backtest",
                 "--prereg", str(repo / "prereg" / APPROVED),
                 "--window", "train-1", "--variant", "1", "--pair"])
    capsys.readouterr()
    assert code == 64
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts
    assert refused[0]["data"]["sequence"] is None


def test_unknown_window_records_one_failure(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    monkeypatch.chdir(repo)
    code = main(["--config", str(repo / "config" / "trada.toml"), "backtest",
                 "--prereg", str(repo / "prereg" / APPROVED),
                 "--window", "test-1", "--variant", "1"])
    capsys.readouterr()
    assert code == 64
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts
    assert refused[0]["data"]["window"] == "test-1"


def test_abbreviated_window_missing_pair_records_one_failure(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code = main(["--config", str(repo / "config" / "trada.toml"), "backtest",
                 "--prereg", str(repo / "prereg" / APPROVED), "--win", "train-1", "--pair"])
    assert code == 64
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


def test_ledger_verify_refuses_empty_and_finds_orphan_reports(tmp_path):
    clock = FixedClock(NOW)
    ledger = Ledger(tmp_path, clock)
    ok, _ = ledger.verify()
    assert not ok
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    orphan = tmp_path / "reports" / "99"
    orphan.mkdir(parents=True)
    (orphan / "report.json").write_text(json.dumps({"schema": "trada/backtest-report/1"}))
    ok2, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok2 and "orphan" in detail
