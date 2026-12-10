"""PR B last small fix round (owner decision 2026-12-10): a test for every blocker and
should-fix of the review and SME reports at 1fc56a4. Each test fails on 1fc56a4 (the
rejected final-round head) and passes on the corrected code. The cases mirror the
review and SME probes. Fixtures use literal dates, not new implementation constants.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.cli import main
from trada.clock import SystemClock
from trada.prereg import load_registration
from trada.research import runner
from trada.research.ledger import Ledger
from trada_fetch.source import EodhdSource, FakeOpener, SourceError
from tests.test_review_round5_research import _fetch_env, _SyntheticSource
from tests.test_prb_round4_final import (REPO, _env, _bars, _snapshot, _authorize,
                                         _guarded, _accepted)
from tests.test_prb_sealing import _delivery, CUTOFF
from tests.test_prb_confirmations import (_setup_flag, _issuer_copy, _confirmation_toml,
                                          _append)

APPROVED = "base-trend-001.toml"


def _sibling(repo, text):
    path = repo / "prereg" / "sibling-draft.toml"
    path.write_text(text, encoding="utf-8")
    return path


def _lookback_sibling(repo):
    # The reviewer's valid sibling: variant 4 uses a 188-session lookback, not 189.
    text = (repo / "prereg" / APPROVED).read_text()
    text = text.replace("lookback_sessions = [252, 189, 126]",
                        "lookback_sessions = [252, 189, 188, 126]")
    text = text.replace("[189, 3]", "[188, 3]")
    return _sibling(repo, text)


def _five_variant_draft(repo):
    # The SME's valid five-variant draft from the same directory.
    text = (repo / "prereg" / APPROVED).read_text()
    text = text.replace("order = [[252, 4], [252, 3], [189, 4], [189, 3], [126, 4], [126, 3]]",
                        "order = [[252, 4], [252, 3], [189, 4], [189, 3], [126, 4]]")
    text = text.replace("cumulative_trials = 6", "cumulative_trials = 5")
    text = text.replace("\ntrials = 6", "\ntrials = 5")
    return _sibling(repo, text)


def _refused_records(ledger, n):
    new = ledger.records()[n:]
    refused = [r for r in new if r["type"] == "run_failed" and r["data"].get("refused")]
    starts = [r for r in new if r["type"] in ("run_started", "run_completed")]
    return refused, starts


# --- B1: only the approved registration selects the grid and sizing -----------------

def test_b1_sibling_lookback_registration_is_refused(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    sibling = _lookback_sibling(repo)
    load_registration(sibling)  # the draft itself is a valid registration
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="4", reg=sibling)
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts
    assert "score" not in o


def test_b1_five_variant_draft_runs_no_partial_grid(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    draft = _five_variant_draft(repo)
    load_registration(draft)
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="all", reg=draft)
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


def test_b1_approved_file_runs_all_six(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="all")
    assert code == 0, (code, o, e)
    assert len(books) == 6
    doc = json.loads(o)
    assert len(doc["selection"]["variants"]) == 6


def test_b1_init_refuses_a_sibling_registration(tmp_path, monkeypatch, capsys):
    repo, research = _fetch_env(tmp_path, monkeypatch, with_ledger=False)
    sibling = _lookback_sibling(repo)
    monkeypatch.chdir(repo)
    cfg = str(repo / "config" / "trada.toml")
    code = main(["--config", cfg, "research", "--prereg", str(sibling), "init"])
    capsys.readouterr()
    assert code == 64
    assert not (research / "ledger" / "run-ledger.jsonl").exists()
    # The approved file initializes the ledger (anchor).
    code = main(["--config", cfg, "research", "--prereg", str(repo / "prereg" / APPROVED), "init"])
    capsys.readouterr()
    assert code == 0
    assert (research / "ledger" / "run-ledger.jsonl").exists()


# --- B2: the vendor cannot confirm its own price at either gate ---------------------

@pytest.mark.parametrize("reference", [
    "Source: https://eodhd.com/api/eod/SPY",
    "https://www.eodhd.com/api/eod/SPY",
    "https://sub.eodhd.com/api/eod/SPY",
])
def test_b2_vendor_or_multi_url_source_is_refused(tmp_path, monkeypatch, reference):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"{reference} 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_b2_fee_address_with_another_hash_is_refused(tmp_path, monkeypatch):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    assert sha != p.fees.document_sha256
    # The actual fee-document URL (a literal public address), with a different valid
    # copy hash: still refused. A literal, not a new constant, so it runs on old heads.
    fee_url = "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf"
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"{fee_url} 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_b2_issuer_host_passes_both_gates(tmp_path, monkeypatch):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_b2_guard_refuses_a_vendor_source_after_acceptance(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good = f"https://issuer.example/notice 2026-12-08 sha256:{sha}"
    _append(repo, _confirmation_toml(rd, repd, independent_source=good))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    # Rewrite the committed confirmation's structured source_url to the vendor's own
    # address. The guard re-verifies confirmations on the snapshot history and refuses it.
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text().replace(
        'source_url = "https://issuer.example/notice"',
        'source_url = "https://eodhd.com/api/eod/SPY"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


# --- S1: field-evidence dates are canonical ISO and compared parsed -----------------

@pytest.mark.parametrize("end", ["20261204", "20260101"])
def test_s1_basic_format_coverage_end_is_refused(tmp_path, monkeypatch, end):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    ev["range_end"] = end
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)


def test_s1_basic_format_retrieval_date_is_refused(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    ev["fields"]["open"]["retrieved_on"] = "20261208"
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)


# --- S2: the source facts carry the design B.2 meaning ------------------------------

def test_s2_source_facts_match_design_b2(tmp_path, monkeypatch):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    facts = report["source_facts"]
    assert "capital" in facts["V14"]["topic"].lower()
    assert "payment-date" in facts["V15"]["topic"].lower() and "2005" in facts["V15"]["topic"]
    assert "volume" in facts["V17"]["topic"].lower() and "adjusted_close" in facts["V17"]["topic"]
    assert "V20" in facts and "declaration" in facts["V20"]["topic"].lower()
    assert "dividend" in facts["V20"]["topic"].lower() and "split" in facts["V20"]["topic"].lower()
    assert "pay date" in facts["V15"]["registered_statement"]
    assert facts["V17"]["registered_statement"] == p.raw["data"]["adjustment"]


# --- S3: a real request that fails argument parsing records one refusal -------------

def test_s3_missing_pair_value_records_one_failure(tmp_path, monkeypatch, capsys):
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


def test_s3_unknown_window_records_one_failure(tmp_path, monkeypatch, capsys):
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


# --- S4: one config lookup rule for init, preview, snapshot and run -----------------

def test_s4_run_uses_the_adjacent_config_without_selectors(tmp_path, monkeypatch, capsys):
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


# --- S5: the small follow-ups under the owner's stop rule ---------------------------

def test_s5_legacy_mixed_generation_is_refused(tmp_path, monkeypatch, capsys):
    from trada.data.cache import (GenerationMeta, write_generation, bar_content_digest,
                                  _parse_csv_bytes, BAR_COLUMNS, generation_digest)
    from trada.canonical import sha256_hex
    repo, research, p = _env(tmp_path, monkeypatch)
    cal = runner.load_default_calendar()
    src = _SyntheticSource(p)
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    # The old writer used the requested delivery end as the cutoff and mixed later rows
    # into the market files. A later row carries an invalid class.
    end = date(2011, 2, 4)
    bars = {s: src.fetch_bars(s, p.history_start, end) for s in (*p.symbols, p.risk_free_proxy)}
    meta = GenerationMeta(p.data_source, p.data_plan, "2026-12-08", "2026-12-10T18:00:00Z",
                          end.isoformat(), cal.name, cal.version, cal.sha256)
    write_generation(cache, "g1", meta, bars=bars)
    gen = cache / "v1" / "eodhd" / "generations" / "g1"
    spy = gen / "bars" / "SPY.csv"
    lines = spy.read_text().splitlines()
    last = lines[-1].split(",")
    last[1] = "broken"  # a Bar object cannot hold an invalid class; write it raw
    lines[-1] = ",".join(last)
    raw = ("\n".join(lines) + "\n").encode()
    spy.write_bytes(raw)
    manifest = json.loads((gen / "manifest.json").read_text())
    rows = _parse_csv_bytes(raw, BAR_COLUMNS, "SPY bars")
    for e in manifest["files"]:
        if e["symbol"] == "SPY" and e["kind"] == "bars":
            e["sha256"] = sha256_hex(raw)
            e["content_digest"] = bar_content_digest(rows)
    manifest["generation_digest"] = generation_digest(manifest)
    (gen / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=1))
    for cmd in ("check", "snapshot"):
        code = main(["fetch", cmd])
        cap = capsys.readouterr()
        assert code == 64, (cmd, code, cap.out, cap.err)
        assert "legacy mixed" in cap.out
        assert "broken" not in cap.out and "2011-02-04" not in cap.out


def test_s5_second_distribution_cannot_supply_the_replacement_digest(tmp_path, monkeypatch):
    from trada.data.events import Dividend
    from trada.data.cache import event_content_digest, events_to_rows
    ex = date(2006, 3, 15)

    class TwoDividends(_SyntheticSource):
        def fetch_events(self, s, start, end):
            if s != "SPY":
                return (), ()
            big = Dividend(s, ex, D(20), date(2006, 3, 30),
                           announced_on=date(2006, 3, 1), evidence_kind="date_only")
            small = Dividend(s, ex, D("0.20"), date(2006, 3, 31),
                             announced_on=date(2006, 3, 1), evidence_kind="date_only")
            return (big, small), ()

        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "SPY":
                return bars
            factor = 1 + D("20.20") / next(b.close for b in bars if b.day == ex)
            return tuple(replace(b, vendor_adj_close=b.close * (factor if b.day >= ex else 1))
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = TwoDividends(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64  # the large-dividend flag blocks before any confirmation
    pd = repo / "prereg"
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, pd, cache, research)
    flags = res["blocking"]
    assert len(flags) == 1, [i.detail for i in flags]
    rd = flags[0].record_digest
    big, small = src.fetch_events("SPY", ex, ex)[0]
    big_hash = event_content_digest(events_to_rows((big,), (), ()))
    small_hash = event_content_digest(events_to_rows((small,), (), ()))
    assert big_hash != small_hash
    sha = _issuer_copy(research, b"SPY pays USD 0.20 per share on the March 15 2006 ex-date.")
    res_path = repo / "prereg" / "base-trend-001.resolutions.toml"
    base_text = res_path.read_text()
    # The small distribution's digest must NOT clear the large-dividend flag.
    _append(repo, _confirmation_toml(rd, small_hash,
                                     independent_source=f"https://issuer.example/2006-notice 2026-12-08 sha256:{sha}"))
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)
    # The exact flagged event's digest clears it.
    res_path.write_text(base_text + _confirmation_toml(
        rd, big_hash, independent_source=f"https://issuer.example/2006-big 2026-12-08 sha256:{sha}"))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)


@pytest.mark.parametrize("field", ["recordDate", "paymentDate"])
def test_s5_undated_split_with_a_training_dated_field_stops(tmp_path, monkeypatch, field):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    replies = src._opener.responses
    row = {"date": None, "split": "2/1", field: "2008-01-15"}
    for url in list(replies):
        if "/splits/SPY?" in url:
            replies[url] = json.dumps([row]).encode()
    rc, out, err = _bars(EodhdSource(FakeOpener(replies)))
    assert rc == 64, (rc, out, err)


def test_s5_negative_adjusted_references_stop(tmp_path, monkeypatch):
    class NegativeAdjusted(_SyntheticSource):
        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "IEF":
                return bars
            return tuple(replace(b, vendor_adj_close=-b.close) if b.close is not None else b
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = NegativeAdjusted(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


def test_s5_whitespace_owner_or_reason_is_refused(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    base = vf.read_text()
    for old, new in [('accepted_by = "irbux"', 'accepted_by = "   "'),
                     ('accepted_by = "irbux"', 'accepted_by = " <owner> "'),
                     ('reason = "owner acceptance"', 'reason = "   "')]:
        vf.write_text(base.replace(old, new))
        code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
        assert code == 64, (old, new, code, o, e)
        assert not books


def test_s5_whitespace_image_commit_is_refused(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    monkeypatch.setenv("TRADA_CODE_COMMIT", "   ")
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "image commit" in e
    assert not books


# --- E1: the vendor credential variable and the fixed data host ---------------------

@pytest.mark.parametrize("value", [
    "https://evil.example/api/eod",
    "https://www.eodhd.com/api/eod",
    "https://eodhd.com/api/div",
    "http://eodhd.com/api/eod",
    "https://eodhd.com/api/eod/extra",
])
def test_e1_wrong_api_url_refuses_the_fetch(monkeypatch, value):
    monkeypatch.setenv("EODHD_API_URL", value)
    monkeypatch.setenv("EODHD_API_TOKEN", "fake-key-xyz")
    url = "https://eodhd.com/api/eod/SPY?from=2005-01-03&to=2005-01-04&fmt=json&api_token=fake-key-xyz"
    src = EodhdSource(FakeOpener({url: b"[]"}))
    with pytest.raises(SourceError) as exc:
        src.fetch_bars("SPY", date(2005, 1, 3), date(2005, 1, 4))
    assert "EODHD_API_URL" in str(exc.value)
    assert "fake-key-xyz" not in str(exc.value)


@pytest.mark.parametrize("value", ["https://eodhd.com/api/eod", "https://eodhd.com/api/eod/", None])
def test_e1_correct_or_absent_api_url_is_accepted(monkeypatch, value):
    if value is None:
        monkeypatch.delenv("EODHD_API_URL", raising=False)
    else:
        monkeypatch.setenv("EODHD_API_URL", value)
    url = "https://eodhd.com/api/eod/SPY?from=2005-01-03&to=2005-01-04&fmt=json"
    src = EodhdSource(FakeOpener({url: b"[]"}))
    assert src.fetch_bars("SPY", date(2005, 1, 3), date(2005, 1, 4)) == ()


def test_e1_key_never_leaks_on_a_failed_request(monkeypatch):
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


def test_e1_dividends_and_splits_keep_fixed_paths(monkeypatch):
    monkeypatch.setenv("EODHD_API_URL", "https://eodhd.com/api/eod")
    div_url = "https://eodhd.com/api/div/SPY?from=2005-01-03&to=2005-01-04&fmt=json"
    split_url = "https://eodhd.com/api/splits/SPY?from=2005-01-03&to=2005-01-04&fmt=json"
    opener = FakeOpener({div_url: b"[]", split_url: b"[]"})
    divs, splits = EodhdSource(opener).fetch_events("SPY", date(2005, 1, 3), date(2005, 1, 4))
    assert divs == () and splits == ()
    assert opener.calls == [div_url, split_url]