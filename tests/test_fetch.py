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


def _evidence(tmp_path, p, *, close_form=None):
    import hashlib
    acc = tmp_path / "acceptance"
    acc.mkdir(parents=True, exist_ok=True)
    fd = p.field_definitions
    fields = {}
    for name in ("open", "close", "volume"):
        copy = f"field-{name}.txt"
        body = f"vendor {name} definition: {fd[name]}".encode()
        (acc / copy).write_bytes(body)
        fields[name] = {"address": f"https://vendor.example/doc#{name}",
                        "retrieved_on": "2026-12-08",
                        "sha256": hashlib.sha256(body).hexdigest(),
                        "copy": copy, "quoted": fd[name]}
    return {"schema": "trada/field-evidence/1",
            "range_start": p.history_start.isoformat(), "range_end": p.history_end.isoformat(),
            "close_form": close_form or fd["close_accepted_forms"][0], "fields": fields}, acc


def test_t94_unknown_close_form_rejected(tmp_path):
    from trada_fetch.field_evidence import verify_field_evidence, FieldEvidenceError
    p = make_prereg()
    evidence, acc = _evidence(tmp_path, p, close_form="single_venue")
    with pytest.raises(FieldEvidenceError):
        verify_field_evidence(evidence, p.field_definitions, fee_sha256=p.fees.document_sha256,
                              fee_address=p.raw["fees"]["schedule"],
                              history_start=p.history_start.isoformat(),
                              history_end=p.history_end.isoformat(), acceptance_dir=acc)


def test_acceptance_report_names_the_required_facts(tmp_path):
    from trada_fetch.acceptance import build_acceptance_report
    from trada.data.quality import QualityReport
    from trada.prereg import Build
    p = make_prereg()
    evidence, acc = _evidence(tmp_path, p)
    build = Build(p.id, "commit1", "sha256:src", "sha256:settings", ("qa",),
                  "irbux", "2026-12-09", "sha256:build")
    report = build_acceptance_report(QualityReport(), snapshot_digest="sha256:snap",
                                     generation_id="g1", prereg=p, build=build, evidence=evidence,
                                     close_form=evidence["close_form"], confirmations=(),
                                     scope="train-1", vintage=1)
    assert report["snapshot_digest"] == "sha256:snap"
    assert report["registration"]["id"] == p.id
    assert report["build"]["code_commit"] == "commit1"
    assert report["field_evidence"]["close_form"] == evidence["close_form"]
    assert set(report["field_evidence"]["fields"]) == {"open", "close", "volume"}
    assert report["passing"] is True