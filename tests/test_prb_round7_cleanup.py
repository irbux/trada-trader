"""PR B pre-QA cleanup round at 145ab8c: the SME should-fix, the two nits and the
shared-validator follow-up. The V20 registered statement matches the code (a split with
no known notice stops the snapshot; an undated cash distribution posts at the ex-date
close and is recorded as unknown). Fetch loads the registration only inside the guard's
authorization. The shared source_url validator refuses a bad explicit port and a legacy
numeric host form at both gates; an issuer host with :443 and an ordinary issuer host
still pass. Each fix-test fails on 145ab8c; the behavioral controls pass on both heads.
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
from trada.data.events import Dividend
from trada.prereg import load_registration
from trada.research.ledger import Ledger
from trada.clock import SystemClock
from tests.test_prb_round4_final import REPO, _env, _bars, _snapshot, _authorize, _guarded
from tests.test_prb_confirmations import _setup_flag, _issuer_copy, _confirmation_toml, _append
from tests.test_review_round5_research import _SyntheticSource

APPROVED = "base-trend-001.toml"


# --- SME should-fix: the V20 registered statement matches the code -------------------

class _UndatedCashDividend(_SyntheticSource):
    """SPY pays one 0.08 USD cash dividend with a pay date and no declaration date. The
    vendor adjusted close carries the distribution, so the adjustment checks agree."""

    ex = date(2006, 3, 15)

    def fetch_events(self, symbol, start, end):
        if symbol != "SPY":
            return (), ()
        return (Dividend(symbol, self.ex, D("0.08"), date(2006, 3, 30)),), ()

    def fetch_bars(self, symbol, start, end):
        bars = super().fetch_bars(symbol, start, end)
        if symbol != "SPY":
            return bars
        factor = 1 + D("0.08") / next(b.close for b in bars if b.day == self.ex)
        return tuple(replace(b, vendor_adj_close=b.close * (factor if b.day >= self.ex else 1))
                     for b in bars)


def test_v20_statement_matches_the_code_for_an_undated_cash_dividend(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _UndatedCashDividend(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)  # an undated cash distribution does not stop the snapshot
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    assert report["unknown_distribution_count"] == 1
    assert not any(i["check"] == 11 for i in report["visible_issues"])
    statement = report["source_facts"]["V20"]["registered_statement"]
    # A split with no known notice stops the snapshot (check 11).
    assert "split with no known notice stops the snapshot" in statement
    assert "check 11" in statement
    # An undated cash distribution posts at the ex-date close and is recorded as unknown.
    assert "undated cash distribution" in statement
    assert "ex-date close" in statement
    assert "unknown distribution" in statement
    # The old blanket wording (any visible event stops the snapshot) is gone.
    assert "visible event" not in statement


def test_v20_split_with_no_known_notice_stops_the_snapshot(tmp_path, monkeypatch):
    from tests.test_prb_round3_review1 import _SplitSource
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _SplitSource(p, announced=None)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)  # a split with no known notice stops the snapshot


# --- Reviewer nit: fetch loads the registration only inside the guard ----------------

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


# --- Follow-up: the shared validator refuses a bad port and a numeric host form ------

@pytest.mark.parametrize("url", [
    "https://issuer.example:abc/notice",
    "https://issuer.example:65536/notice",
    "https://issuer.example:99999/notice",
    "https://issuer.example:-1/notice",
    "https://issuer.example:0x10/notice",
])
def test_validate_source_url_refuses_a_bad_port(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


@pytest.mark.parametrize("url", [
    "https://2130706433/notice",
    "https://0x7f.1/notice",
    "https://127.1/notice",
    "https://0x7f000001/notice",
    "https://issuer.123/notice",
    "https://issuer.0x1/notice",
])
def test_validate_source_url_refuses_numeric_host_forms(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


@pytest.mark.parametrize("url", [
    "https://issuer.example:443/notice",
    "https://issuer.example/notice",
])
def test_validate_source_url_accepts_explicit_port_and_ordinary_host(url):
    from trada_fetch.source_url import validate_source_url
    host = validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")
    assert host == "issuer.example"


@pytest.mark.parametrize("url", [
    "https://issuer.example:abc/notice",
    "https://issuer.example:65536/notice",
    "https://2130706433/notice",
    "https://0x7f.1/notice",
    "https://127.1/notice",
    "https://0x7f000001/notice",
])
def test_bad_port_and_numeric_source_url_is_refused_at_snapshot(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


@pytest.mark.parametrize("url", [
    "https://issuer.example:65536/notice",
    "https://2130706433/notice",
    "https://127.1/notice",
])
def test_bad_port_and_numeric_source_url_is_refused_at_the_guard(tmp_path, monkeypatch, capsys, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    good_url = "https://issuer.example/notice"
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=good_url))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text().replace(f'source_url = "{good_url}"', f'source_url = "{url}"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    new = ledger.records()[n:]
    refused = [r for r in new if r["type"] == "run_failed" and r["data"].get("refused")]
    starts = [r for r in new if r["type"] in ("run_started", "run_completed")]
    assert len(refused) == 1 and not starts


@pytest.mark.parametrize("url", [
    "https://issuer.example:443/notice",
    "https://issuer.example/notice",
])
def test_issuer_source_url_with_port_passes_the_snapshot(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_issuer_source_url_with_port_passes_the_guard(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example:443/notice"))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 0, (code, o, e)
