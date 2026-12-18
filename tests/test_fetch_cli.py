"""The fetch command: prerequisites, registration and config binding, vendor endpoint and token."""

import json
import os
from datetime import date
from pathlib import Path

import pytest

import trada_fetch
from trada.cli import main
from trada.clock import FixedClock
from trada.prereg import load_registration
from trada.research.ledger import Ledger
from trada_fetch.source import EodhdSource, FakeOpener, SourceError

from tests.support.fetch_env import (
    _accepted,
    _bars,
    _delivery,
    _env,
    _FakeSource,
    _fetch_env,
    _field_evidence,
    _passing_fetch_env,
    _SyntheticSource,
    NOW,
)


def test_the_fetch_request_still_starts_at_the_shv_inception():
    from trada.data.quality import SHV_FIRST_SESSION, SHV_INCEPTION
    assert (SHV_INCEPTION, SHV_FIRST_SESSION) == (date(2007, 1, 5), date(2007, 1, 11))


def test_fetch_bars_refuses_without_token_before_any_request(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    # clean_env removes EODHD_API_TOKEN; the real fetch path must refuse before a request.
    calls = []

    def opener(url):
        calls.append(url)
        return b"[]"

    code = trada_fetch.main("bars", opener=opener)
    assert code == 64
    out = capsys.readouterr().out
    assert "refused" in out and "EODHD_API_TOKEN" in out
    assert calls == []  # no request was made
    assert "https://" not in out  # no URL or key is printed


REPO = Path(__file__).resolve().parent.parent


SYMBOLS = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"]


def test_request_wholly_before_the_calendar_exits_data_error(tmp_path, capsys):
    from trada.cli import main
    fixture = tmp_path / "f.json"
    fixture.write_text(json.dumps({"schema": "trada/synthetic/1", "seed": 7, "symbols": SYMBOLS,
                                   "base_price": "100", "drift_bps": "2", "vol_bps": "50"}))
    code = main(["--config", str(REPO / "config" / "trada.toml"), "backtest",
                 "--prereg", str(REPO / "prereg" / "base-trend-001.toml"),
                 "--synthetic", str(fixture), "--start", "2004-12-01", "--end", "2004-12-31",
                 "--variant", "1"])
    capsys.readouterr()
    assert code == 7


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
    from tests.support.fetch_env import NOW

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


def test_missing_sizing_table_stops_fetch(tmp_path, monkeypatch):
    import re
    repo, research, p = _env(tmp_path, monkeypatch)
    cfg = repo / "config" / "trada.toml"
    orig = cfg.read_text()
    text = re.sub(r"(?ms)^\[sizing\]\n.*?(?=^\[|\Z)", "", orig)
    assert text != orig
    cfg.write_text(text)
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 64, (rc, out, err)
    assert "sizing" in (out + err)


def test_preview_honors_the_selected_config(tmp_path, monkeypatch, capsys):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _SyntheticSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    other = repo / "config" / "mistyped.toml"
    other.write_text((repo / "config" / "trada.toml").read_text().replace("headroom = 0.01", "headroom = 0.02"))
    monkeypatch.chdir(repo)
    code = main(["--config", str(other), "fetch", "check"])
    cap = capsys.readouterr()
    assert code == 64, (code, cap.out, cap.err)


APPROVED = "base-trend-001.toml"


def test_run_uses_the_adjacent_config_without_selectors(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    monkeypatch.delenv("TRADA_CONFIG", raising=False)
    monkeypatch.chdir(repo)
    # Preview with no selector uses the adjacent config (anchor).
    assert main(["fetch", "check"]) == 0
    capsys.readouterr()
    # The real run uses the same default (SME 5).
    code = main(["backtest", "--prereg", str(repo / "prereg" / APPROVED),
                 "--window", "train-1", "--variant", "1", "--json"])
    cap = capsys.readouterr()
    assert code == 0, (code, cap.out, cap.err)


@pytest.mark.parametrize("value", [
    "https://evil.example/api/eod",
    "https://www.eodhd.com/api/eod",
    "https://eodhd.com/api/div",
    "http://eodhd.com/api/eod",
    "https://eodhd.com/api/eod/extra",
])
def test_wrong_api_url_refuses_the_fetch(monkeypatch, value):
    monkeypatch.setenv("EODHD_API_URL", value)
    monkeypatch.setenv("EODHD_API_TOKEN", "fake-key-xyz")
    url = "https://eodhd.com/api/eod/SPY?from=2005-01-03&to=2005-01-04&fmt=json&api_token=fake-key-xyz"
    src = EodhdSource(FakeOpener({url: b"[]"}))
    with pytest.raises(SourceError) as exc:
        src.fetch_bars("SPY", date(2005, 1, 3), date(2005, 1, 4))
    assert "EODHD_API_URL" in str(exc.value)
    assert "fake-key-xyz" not in str(exc.value)


@pytest.mark.parametrize("value", ["https://eodhd.com/api/eod", "https://eodhd.com/api/eod/", None])
def test_correct_or_absent_api_url_is_accepted(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("EODHD_API_URL", raising=False)
    else:
        monkeypatch.setenv("EODHD_API_URL", value)
    url = "https://eodhd.com/api/eod/SPY?from=2005-01-03&to=2005-01-04&fmt=json"
    src = EodhdSource(FakeOpener({url: b"[]"}))
    assert src.fetch_bars("SPY", date(2005, 1, 3), date(2005, 1, 4)) == ()


def test_fetch_uses_the_approved_registration_object(tmp_path, monkeypatch):
    import trada.prereg as prereg_mod
    repo, research, p = _env(tmp_path, monkeypatch)
    # The authorization step returns the approved object; fetch must use it and never
    # reopen the file. A reopen after approval raises (review 5).
    monkeypatch.setattr(trada_fetch, "_prerequisites", lambda *a, **k: ([], p))

    def boom(*a, **k):
        raise AssertionError("fetch reopened the registration file after approval")

    monkeypatch.setattr(prereg_mod, "load_registration", boom)
    assert trada_fetch.main("bars", source_obj=_SyntheticSource(p)) == 0


def test_fetch_prerequisites_loads_the_registration_only_in_the_guard(tmp_path, monkeypatch):
    import trada.prereg as prereg_mod
    repo, research, p = _env(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise AssertionError("fetch loaded the registration outside the guard's authorization")

    # The guard holds its own module-level reference; a fresh function-level import in
    # fetch would pick up this patched raiser (the unused read at 145ab8c).
    monkeypatch.setattr(prereg_mod, "load_registration", boom)
    prereg_dir = Path(os.environ["TRADA_PREREG_DIR"])
    missing, approved = trada_fetch._prerequisites(research, prereg_dir, "base-trend-001")
    assert missing == []
    assert approved is not None and approved.sha256 == p.sha256


def test_fetch_refuses_without_build_or_ledger_not_vintage(tmp_path, monkeypatch, capsys):
    _fetch_env(tmp_path, monkeypatch, with_build=False)
    assert trada_fetch.main("bars", source_obj=_FakeSource(["SPY"])) == 64
    _fetch_env(tmp_path, monkeypatch, with_ledger=False)
    assert trada_fetch.main("bars", source_obj=_FakeSource(["SPY"])) == 64
    repo, research = _fetch_env(tmp_path, monkeypatch)
    code = trada_fetch.main("bars", source_obj=_FakeSource(["SPY"]),
                            start=date(2005, 1, 3), end=date(2005, 1, 10))
    capsys.readouterr()
    assert code == 0
    ledger = Ledger(research, FixedClock(NOW))
    assert any(r["type"] == "fetch" for r in ledger.records())


def test_fetch_check_preview_and_snapshot_artifacts(tmp_path, monkeypatch, capsys):
    repo, research, src, p = _passing_fetch_env(tmp_path, monkeypatch)
    assert trada_fetch.main("bars", source_obj=src) == 0
    # check is a preview: it accepts nothing (no report file, no acceptance receipt).
    assert trada_fetch.main("check", source_obj=src) == 0
    assert not (research / "acceptance" / "current").exists()
    assert trada_fetch.main("snapshot", source_obj=src) == 0
    capsys.readouterr()
    snap = research / "snapshots" / "vintage-1"
    assert (snap / "manifest.json").is_file()
    assert (snap / "report.json").is_file()
    ledger = Ledger(research, FixedClock(NOW))
    types = [r["type"] for r in ledger.records()]
    assert "vintage_accepted" in types and "acceptance_report" not in types
    accepted = [r for r in ledger.records() if r["type"] == "vintage_accepted"][-1]
    assert accepted["data"]["number"] == 1 and accepted["data"]["scope"] == "train-1"
