"""PR B: fetch and ledger-init prerequisites bind the approved inputs and the effective
settings (review 7 / SME 11, item 12). The addendum removes the git-history proof; the
gate now binds the registration, evidence and initial resolutions hashes to the approval
and the running build and operative settings to the newest build entry.
"""

from __future__ import annotations

from trada.cli import main
from tests.test_review_round5_research import _fetch_env, _FakeSource


def test_fetch_refuses_an_empty_build_file(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    (repo / "prereg" / "base-trend-001.build.toml").write_text("")
    import trada_fetch
    code = trada_fetch.main("bars", source_obj=_FakeSource(["SPY"]))
    capsys.readouterr()
    assert code == 64


def test_fetch_refuses_a_changed_registration(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    reg = repo / "prereg" / "base-trend-001.toml"
    reg.write_text(reg.read_text() + "\n# changed\n", encoding="utf-8")
    import trada_fetch
    code = trada_fetch.main("bars", source_obj=_FakeSource(["SPY"]))
    out = capsys.readouterr().out
    assert code == 64
    assert "registration differs from the approved hash" in out


def test_fetch_refuses_a_changed_config_headroom(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    cfg = repo / "config" / "trada.toml"
    cfg.write_text(cfg.read_text().replace("headroom = 0.01", "headroom = 0.02"), encoding="utf-8")
    import trada_fetch
    code = trada_fetch.main("bars", source_obj=_FakeSource(["SPY"]))
    out = capsys.readouterr().out
    assert code == 64
    assert "effective settings differ" in out


def test_research_init_refuses_without_a_build(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch, with_build=False, with_ledger=False)
    code = main(["research", "--prereg", str(repo / "prereg" / "base-trend-001.toml"), "init"])
    capsys.readouterr()
    assert code == 64


def test_research_init_refuses_a_changed_config_headroom(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch, with_build=True, with_ledger=False)
    cfg = repo / "config" / "trada.toml"
    cfg.write_text(cfg.read_text().replace("headroom = 0.01", "headroom = 0.02"), encoding="utf-8")
    code = main(["research", "--prereg", str(repo / "prereg" / "base-trend-001.toml"), "init"])
    out = capsys.readouterr().out
    assert code == 64


def test_research_init_succeeds_with_a_build(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch, with_build=True, with_ledger=False)
    code = main(["research", "--prereg", str(repo / "prereg" / "base-trend-001.toml"), "init"])
    out = capsys.readouterr().out
    assert code == 0, out
    assert "ledger started" in out


def test_fetch_bars_refuses_ledger_missing_final_newline(tmp_path, monkeypatch, capsys):
    from datetime import date

    import trada_fetch
    from trada.clock import FixedClock
    from trada.data.bars import regular_bar
    from trada.models import ExitCode
    from trada.research.ledger import Ledger
    from tests.support.backtest import D
    from tests.test_research_cli import NOW

    repo, research = _fetch_env(tmp_path, monkeypatch)
    ledger = Ledger(research, FixedClock(NOW))
    unterminated = ledger.path.read_bytes().removesuffix(b"\n")
    ledger.path.write_bytes(unterminated)
    assert ledger.verify() == (True, "")

    class _OneBarSource:
        name = "eodhd"
        data_host = "eodhd.com"

        def fetch_bars(self, symbol: str, start: date, end: date) -> tuple[object, ...]:
            return (regular_bar(start, D(100), D(101), D(99), D(100), D(1000), D(100)),)

        def fetch_events(self, symbol: str, start: date, end: date) -> tuple[tuple[()], tuple[()]]:
            return (), ()

    monkeypatch.setenv("EODHD_API_TOKEN", "placeholder")
    monkeypatch.setattr(trada_fetch, "EodhdSource", lambda opener=None: _OneBarSource())

    code = main([
        "--config", str(repo / "config" / "trada.toml"),
        "fetch", "bars", "--registration", "base-trend-001",
    ])
    out, err = capsys.readouterr()

    assert code == int(ExitCode.INTERNAL), (code, out, err)
    assert ledger.path.read_bytes() == unterminated
    assert ledger.verify() == (True, "")
    assert "LedgerError" in err and "newline" in err
    head = ledger.head()
    assert head is not None
    for forbidden in (str(research), "run-ledger.jsonl", str(head["hash"])):
        assert forbidden not in out + err, (forbidden, out, err)

    assert main(["research", "verify"]) == int(ExitCode.OK)
    capsys.readouterr()