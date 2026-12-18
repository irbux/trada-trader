"""Step 5 tests: fetch adapter (T46), the import boundary (T47), sealing (T58)."""

from __future__ import annotations

import ast
import json
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

import trada
from trada.data.cache import GenerationMeta, PinnedReader, write_generation
from trada_fetch.source import EodhdSource, FakeOpener, SourceError

from tests.support.backtest import calendar, D, make_prereg
from tests.support.fetch_env import _bars, _delivery, _env, CUTOFF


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


def test_adapter_uses_the_unrestated_dividend_amount():
    # EODHD value is restated for later splits; unadjustedValue is the cash as paid
    # on the ex-date basis. The book must use the latter (S3).
    div_url = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-31&fmt=json"
    split_url = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-31&fmt=json"
    rows = [{"date": "2005-01-10", "value": "0.25", "unadjustedValue": "1.00",
             "currency": "USD", "paymentDate": "2005-01-15",
             "declarationDate": "2005-01-03"}]
    opener = FakeOpener({div_url: json.dumps(rows).encode(), split_url: b"[]"})
    divs, _ = EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 31))
    assert divs[0].amount == D("1.00")


def test_adapter_rejects_a_non_usd_dividend_currency():
    div_url = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-31&fmt=json"
    split_url = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-31&fmt=json"
    rows = [{"date": "2005-01-10", "unadjustedValue": "1.00", "currency": "EUR"}]
    opener = FakeOpener({div_url: json.dumps(rows).encode(), split_url: b"[]"})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 31))


EOD = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-03&fmt=json"


def _row(day="2005-01-03", **kw):
    base = {"date": day, "open": "100", "high": "101", "low": "99", "close": "100",
            "volume": "1000"}
    base.update(kw)
    return base


def test_adapter_sends_the_environment_credential(monkeypatch):
    monkeypatch.setenv("EODHD_API_TOKEN", "secret-token-123")
    url = EOD + "&api_token=secret-token-123"
    opener = FakeOpener({url: json.dumps([_row()]).encode()})
    bars = EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    assert bars[0].close == D(100)
    assert opener.calls == [url]  # the paid-plan credential is sent from the environment


def test_adapter_refuses_an_out_of_range_returned_date():
    opener = FakeOpener({EOD: json.dumps([_row(day="2005-01-04")]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))


def test_adapter_refuses_a_non_session_returned_date():
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-09&fmt=json"
    # 2005-01-08 is a Saturday: in range but not an exchange session.
    opener = FakeOpener({url: json.dumps([_row(day="2005-01-08")]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 9))


def test_missing_volume_with_no_price_is_a_data_error_not_no_trade():
    row = {"date": "2005-01-03", "open": "", "high": "", "low": "", "close": "", "volume": ""}
    opener = FakeOpener({EOD: json.dumps([row]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))


def test_explicit_zero_volume_is_a_no_trade_session():
    row = {"date": "2005-01-03", "open": "", "high": "", "low": "", "close": "", "volume": "0"}
    opener = FakeOpener({EOD: json.dumps([row]).encode()})
    bars = EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    assert bars[0].bar_class == "no_trade"


def test_error_output_hides_the_credential_and_url(monkeypatch):
    monkeypatch.setenv("EODHD_API_TOKEN", "secret-token-123")
    opener = FakeOpener({})  # no response: the opener fails on the token-bearing URL
    with pytest.raises(SourceError) as exc:
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    message = str(exc.value)
    assert "secret-token-123" not in message
    assert "api_token" not in message
    assert "https://" not in message


def test_adapter_refuses_an_unclosed_session():
    from trada_fetch.source import EodhdSource, FakeOpener, SourceError
    rt = datetime(2005, 1, 3, 15, 0, tzinfo=timezone.utc)
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-03&fmt=json"
    row = {"date": "2005-01-03", "open": "100", "high": "101", "low": "99", "close": "100", "volume": "1000"}
    opener = FakeOpener({url: json.dumps([row]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener, retrieval_time=rt).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))


def test_adapter_refuses_an_absent_dividend_currency():
    from trada_fetch.source import EodhdSource, FakeOpener, SourceError
    div = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    spl = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    rows = [{"date": "2005-01-05", "unadjustedValue": "1.00", "paymentDate": "2005-01-10"}]
    opener = FakeOpener({div: json.dumps(rows).encode(), spl: json.dumps([]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 10))


def test_adapter_refuses_a_saturday_dividend_ex_date():
    from trada_fetch.source import EodhdSource, FakeOpener, SourceError
    div = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    spl = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-10&fmt=json"
    rows = [{"date": "2005-01-08", "unadjustedValue": "1.00", "currency": "USD"}]
    opener = FakeOpener({div: json.dumps(rows).encode(), spl: json.dumps([]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 10))


def test_adapter_keeps_a_later_malformed_row_unread():
    # items 11, 15: a later-session row is kept raw; it never raises and never prints.
    from trada_fetch.source import EodhdSource, FakeOpener
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2011-03-01&fmt=json"
    rows = [{"date": "2005-01-03", "open": "100", "high": "101", "low": "99", "close": "100", "volume": "1000"},
            {"date": "2011-03-01", "open": "", "high": "", "low": "", "close": "", "volume": ""}]
    opener = FakeOpener({url: json.dumps(rows).encode()})
    src = EodhdSource(opener)
    bars = src.fetch_bars("AAA", date(2005, 1, 3), date(2011, 3, 1))
    assert len(bars) == 1
    assert src.later["AAA"]["bars"][0]["date"] == "2011-03-01"


def test_swapped_vendor_rows_stop_fetch(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    replies = src._opener.responses
    for url in list(replies):
        if "/eod/GLD?" in url:
            rows = json.loads(replies[url])
            idx = [i for i, r in enumerate(rows) if r["date"] <= CUTOFF.isoformat()]
            a, b = idx[10], idx[11]
            rows[a], rows[b] = rows[b], rows[a]
            replies[url] = json.dumps(rows).encode()
    rc, out, err = _bars(EodhdSource(FakeOpener(replies)))
    assert rc == 64, (rc, out, err)


def test_key_never_leaks_on_a_failed_request(monkeypatch):
    import traceback
    monkeypatch.setenv("EODHD_API_TOKEN", "fake-secret-key-12345")

    def failing(url):
        raise RuntimeError("connection failed for " + url)

    src = EodhdSource(failing)
    with pytest.raises(SourceError) as exc:
        src.fetch_bars("SPY", date(2005, 1, 3), date(2005, 1, 4))
    text = "".join(traceback.format_exception(type(exc.value), exc.value, exc.value.__traceback__))
    assert "fake-secret-key-12345" not in str(exc.value)
    assert "fake-secret-key-12345" not in text
    assert "api_token" not in str(exc.value)


def test_dividends_and_splits_keep_fixed_paths(monkeypatch):
    monkeypatch.setenv("EODHD_API_URL", "https://eodhd.com/api/eod")
    div_url = "https://eodhd.com/api/div/SPY?from=2005-01-03&to=2005-01-04&fmt=json"
    split_url = "https://eodhd.com/api/splits/SPY?from=2005-01-03&to=2005-01-04&fmt=json"
    opener = FakeOpener({div_url: b"[]", split_url: b"[]"})
    divs, splits = EodhdSource(opener).fetch_events("SPY", date(2005, 1, 3), date(2005, 1, 4))
    assert divs == () and splits == ()
    assert opener.calls == [div_url, split_url]


def test_adapter_supplies_adjusted_close_splits_and_classes():
    eod = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-04&fmt=json"
    div = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-04&fmt=json"
    spl = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-04&fmt=json"
    opener = FakeOpener({
        eod: json.dumps([{"date": "2005-01-03", "open": "100", "high": "101", "low": "99",
                          "close": "100", "adjusted_close": "95", "volume": "1000"},
                         {"date": "2005-01-04", "open": "", "high": "", "low": "", "close": "",
                          "volume": "0"}]).encode(),
        div: json.dumps([{"date": "2005-01-03", "value": "1", "unadjustedValue": "1",
                          "currency": "USD", "paymentDate": "2005-01-10",
                          "declarationDate": "2004-12-20"}]).encode(),
        spl: json.dumps([{"date": "2005-01-04", "split": "2/1"}]).encode(),
    })
    source = EodhdSource(opener)
    bars = source.fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 4))
    assert bars[0].vendor_adj_close == D(95)
    assert bars[0].bar_class == "regular"
    assert bars[1].bar_class == "no_trade"
    divs, splits = source.fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 4))
    assert splits and splits[0].factor == D(2)
    assert divs[0].announced_on == date(2004, 12, 20)


def test_adapter_refuses_a_redirect_to_another_host():
    from trada_fetch.source import _CheckedRedirect
    handler = _CheckedRedirect("eodhd.com")
    with pytest.raises(SourceError):
        handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/api/eod/AAA")
