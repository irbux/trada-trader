"""PR B: the complete fake-source handoff stays covered end to end (addendum item 4).

fetch bars -> preview check -> snapshot -> owner commit -> guarded six-variant run ->
a failed snapshot on bad data -> a second vintage. Each stage uses the real commands.
The snapshot runs its own checks; acceptance never depends on an earlier report file.
"""

from __future__ import annotations

import json
import subprocess
from datetime import date
from pathlib import Path

import trada_fetch
from trada.cli import main
from trada.clock import FixedClock
from trada.prereg import load_registration
from trada.research.ledger import Ledger
from tests.test_review_round5_research import _fetch_env, _field_evidence, _SyntheticSource
from tests.test_research_cli import CONFIG, NOW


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


def _provenance(monkeypatch, repo):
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
    _provenance(monkeypatch, repo)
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
    _provenance(monkeypatch, repo)
    doc2 = _guarded_all(monkeypatch, repo, research, capsys)
    assert all(r["vintage"] == 2 for r in doc2["results"])
    ledger = Ledger(research, FixedClock(NOW))
    accepted = [r["data"]["number"] for r in ledger.records() if r["type"] == "vintage_accepted"]
    assert accepted == [1, 2]