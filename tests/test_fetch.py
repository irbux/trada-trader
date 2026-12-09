"""Step 5 tests: fetch adapter (T46), the import boundary (T47), sealing (T58)."""

from __future__ import annotations

import ast
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

import trada
from trada.data.cache import GenerationMeta, PinnedReader, write_generation
from trada_fetch.acceptance import AcceptanceError, FieldDoc, run_acceptance
from trada_fetch.source import EodhdSource, FakeOpener, SourceError
from tests.support.backtest import D, calendar, flat_history, make_prereg

CAL = calendar()
PKG = Path(trada.__file__).resolve().parent


def _bars_json():
    return json.dumps([{"date": "2005-01-03", "open": "100", "high": "101",
                        "low": "99", "close": "100", "volume": "1000"}]).encode()


def test_t46_adapter_with_fake_opener():
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-03&fmt=json"
    opener = FakeOpener({url: _bars_json()})
    source = EodhdSource(opener)
    bars = source.fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    assert bars[0].close == D(100)
    assert opener.calls == [url]


def test_t46_adapter_refuses_other_host():
    source = EodhdSource(FakeOpener({}))
    with pytest.raises(SourceError):
        source._get("https://other-host.example/api/eod/AAA")


def test_t46_fetch_writes_generation(tmp_path):
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-03&fmt=json"
    source = EodhdSource(FakeOpener({url: _bars_json()}))
    bars = source.fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    meta = GenerationMeta("eodhd", "All World", "2026-12-08", "2026-12-09T00:00:00Z",
                          "2005-01-03", "XNYS", 1, CAL.sha256)
    manifest = write_generation(tmp_path, "g1", meta, bars={"AAA": bars})
    assert manifest["source"] == "eodhd"
    reader = PinnedReader(tmp_path, "eodhd")
    assert reader.bars("AAA")[0].close == D(100)


def test_t46_fetch_refuses_before_build_authorization(monkeypatch, capsys, tmp_path):
    import trada_fetch
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(tmp_path))
    monkeypatch.setenv("TRADA_PREREG_DIR", str(tmp_path / "prereg"))
    code = trada_fetch.main("bars")
    assert code == 64
    out = capsys.readouterr().out
    assert "refused" in out
    assert "https://" not in out  # never prints a URL


def test_t47_only_fetch_handler_imports_trada_fetch():
    found = []
    for path in sorted(PKG.rglob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name.split(".")[0] == "trada_fetch":
                        found.append((path.name, node.lineno))
            elif isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "trada_fetch":
                found.append((path.name, node.lineno))
    assert {name for name, _ in found} == {"cli.py"}
    # The import is inside the cmd_fetch function, not at module level.
    cli_tree = ast.parse((PKG / "cli.py").read_text())
    for node in ast.walk(cli_tree):
        if isinstance(node, ast.FunctionDef) and node.name == "cmd_fetch":
            inner = [n for n in ast.walk(node) if isinstance(n, ast.Import)
                     and any(a.name == "trada_fetch" for a in n.names)]
            assert inner


def test_t47_one_console_command():
    pyproject = Path(__file__).resolve().parent.parent / "pyproject.toml"
    text = pyproject.read_text()
    assert text.count("trada = ") == 1
    assert "[project.scripts]" in text


def _field_doc(close_form="published_consolidated_close"):
    p = make_prereg()
    fd = p.field_definitions
    return FieldDoc(fd["open"], fd["close"], close_form, fd["volume"], "sha256:doc", "2026-12-08")


def test_t58_sealing_hides_later_detail():
    p = make_prereg()
    # A flag before the seal date and a flag after it.
    days = CAL.sessions_between(date(2005, 1, 3), date(2012, 1, 10))
    from trada.data.bars import History, regular_bar
    bars = []
    for i, day in enumerate(days):
        price = D(100)
        if day == date(2006, 1, 10):
            price = D(130)  # early flag
        if day == date(2011, 6, 1):
            price = D(160)  # later flag (sealed)
        bars.append(regular_bar(day, price, price, price, price))
    hist = History(calendar=CAL, start=days[0], bars={"AAA": tuple(bars)})
    report, sealed = run_acceptance(hist, p.quality, required_start=days[0], required_end=days[-1],
                                    field_doc=_field_doc(), field_definitions=p.field_definitions)
    assert all(i["day"] is None or i["day"] <= "2011-02-01" for i in report["visible_issues"])
    # The visible report holds no later count, date or detail (R6/S12).
    assert "sealed_count" not in report and "sealed_detail" not in report
    assert report["later_sessions"] == "sealed"
    assert any(i["day"] > "2011-02-01" for i in sealed)
    assert report["sealed_digest"]


def test_t94_unknown_close_form_rejected():
    p = make_prereg()
    with pytest.raises(AcceptanceError):
        run_acceptance(flat_history(CAL, ["AAA"], date(2005, 1, 3), date(2005, 1, 10)),
                       p.quality, required_start=date(2005, 1, 3), required_end=date(2005, 1, 10),
                       field_doc=_field_doc("single_venue"), field_definitions=p.field_definitions)