"""PR B review round 1: the complete fake-source handoff stays covered end to end.

fetch bars -> fetch check -> fetch snapshot -> owner commit -> guarded six-variant
run -> a second vintage on a new generation -> a failed recheck that blocks the stale
snapshot. Each stage uses the real commands, not a self-written report. The guarded
run fails on aacaf6b (no HEAD source binding, no recorded-pass binding, successor
vintage refused).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import trada_fetch
import trada.research.guard as guard
from trada.cli import main
from trada.clock import FixedClock
from trada.prereg import load_registration
from trada.research.ledger import Ledger
from tests.test_review_round5_research import _fetch_env, _field_evidence, _SyntheticSource
from tests.test_research_cli import REPO, CONFIG, NOW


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
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setattr(guard, "CHECKOUT", repo, raising=False)
    os.chmod(repo, 0o555)
    return head


def _guarded_all(monkeypatch, repo, research, capsys):
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "all", "--json"])
    out = capsys.readouterr().out
    assert code == 0, out
    return json.loads(out)  # one JSON document for the whole all-variant output


def test_end_to_end_handoff_two_vintages_and_failed_recheck(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    # HEAD must supply the running package files (R-1).
    shutil.copytree(REPO / "src", repo / "src", ignore=shutil.ignore_patterns("__pycache__"))
    _commit(repo, "source")
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    src = _SyntheticSource(p)
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))

    # Vintage 1: fetch, check, snapshot, owner commit.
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
    # The identity binds the actual source of each series and the rate-0 convention.
    ident = doc["results"][0]["identity"]
    assert ident["series_sources"]["SHV"] == "eodhd"
    assert ident["risk_free_train1_convention"] == "rate_zero_before_proxy_inception"

    # Vintage 2: a new generation, a fresh passing check, a second accepted snapshot.
    os.chmod(repo, 0o755)
    assert trada_fetch.main("bars", source_obj=src) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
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

    # A failed recheck on the current generation blocks the stale snapshot (R-3).
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(research / "gone.json"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64