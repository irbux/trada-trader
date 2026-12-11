"""PR B round 2: the real --variant all selects a winner from baseline training returns
(SME 1 / R10 / re-review finding 10). Fails on the restored step-5 code (93c79c5).
"""

from __future__ import annotations

import json

from trada.cli import main
from tests.test_research_cli import _complete_scenario, _provenance, REPO, CONFIG


def test_sme1_r10_real_all_reports_the_selection(tmp_path, monkeypatch, capsys):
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


def test_sme1_r10_real_all_text_prints_the_winner(tmp_path, monkeypatch, capsys):
    repo, research, p = _complete_scenario(tmp_path)
    _provenance(monkeypatch, repo)
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code = main(["--config", str(CONFIG), "backtest",
                 "--prereg", str(repo / "prereg" / "base-trend-001.toml"),
                 "--window", "train-1", "--variant", "all"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "selection: baseline pair (1, 0)" in out
    assert "winner:" in out