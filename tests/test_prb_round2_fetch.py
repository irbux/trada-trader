"""PR B round 2: fetch authorization and ledger-init build prerequisite (finding 1 / SME 6).

Each test fails on the restored step-5 code (93c79c5) and passes after the fix.
"""

from __future__ import annotations

import shutil
from datetime import date

from trada.cli import main
from tests.test_review_round5_research import _fetch_env, _FakeSource


def test_f1_fetch_refuses_without_git_history(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    shutil.rmtree(repo / ".git")  # the build file exists but there is no git history
    import trada_fetch
    code = trada_fetch.main("bars", source_obj=_FakeSource(["SPY"]),
                            start=date(2005, 1, 3), end=date(2005, 1, 10))
    capsys.readouterr()
    assert code == 64


def test_f1_fetch_refuses_an_empty_build_file(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    (repo / "prereg" / "base-trend-001.build.toml").write_text("")  # empty, invalid build
    import trada_fetch
    code = trada_fetch.main("bars", source_obj=_FakeSource(["SPY"]),
                            start=date(2005, 1, 3), end=date(2005, 1, 10))
    capsys.readouterr()
    assert code == 64


def test_f1_research_init_refuses_without_a_committed_build(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch, with_build=False, with_ledger=False)
    code = main(["research", "--prereg", str(repo / "prereg" / "base-trend-001.toml"), "init"])
    capsys.readouterr()
    assert code == 64


def test_f1_research_init_succeeds_with_a_committed_build(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch, with_build=True, with_ledger=False)
    code = main(["research", "--prereg", str(repo / "prereg" / "base-trend-001.toml"), "init"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "ledger started" in out