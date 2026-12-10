"""PR B B2 root-cause round (owner decision 2026-12-10): a test for every item of the
review and SME reports at 62f873b. Each fix-test fails on 62f873b (the rejected head)
and passes on the corrected code. X1 makes the independent source a structured
source_url parsed by urllib.parse; X2 turns off abbreviated long options; X3 names the
V20 declaration-date coverage of dividends and splits; X4 binds the full dividend event
identity, uses the approved registration object in fetch, and requires finite positive
check-6 event references. Fixtures use literal dates, not new implementation constants.
"""

from __future__ import annotations

import os
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

import trada_fetch
from trada.cli import main
from trada.clock import SystemClock
from trada.prereg import load_registration
from trada.research.ledger import Ledger
from tests.test_prb_round4_final import REPO, _env, _bars, _snapshot, _authorize, _guarded, _accepted
from tests.test_prb_sealing import _delivery
from tests.test_prb_confirmations import _setup_flag, _issuer_copy, _confirmation_toml, _append
from tests.test_review_round5_research import _SyntheticSource
from tests.support.backtest import calendar

APPROVED = "base-trend-001.toml"
CAL = calendar()


def _old_form(record_digest, replacement_digest, independent_source, reviewer="qa", author="irbux"):
    # The pre-X1 free-text form: no structured source_url field.
    lines = ['\n[[entry]]', 'kind = "confirm_reported_value"', f'record_digest = "{record_digest}"',
             f'independent_source = "{independent_source}"', f'reviewer = "{reviewer}"',
             f'replacement_digest = "{replacement_digest}"', f'author = "{author}"']
    return "\n".join(lines) + "\n"


def _refused_records(ledger, n):
    new = ledger.records()[n:]
    refused = [r for r in new if r["type"] == "run_failed" and r["data"].get("refused")]
    starts = [r for r in new if r["type"] in ("run_started", "run_completed")]
    return refused, starts


# --- X1: the structured source_url is the only host authority at both gates -----------

@pytest.mark.parametrize("citation", [
    "[EODHD](https://eodhd.com)",   # the reviewer's Markdown link
    "(https://eodhd.com)",          # the SME's parenthesis
    "https://eodhd.com,",           # the SME's comma
])
def test_x1_formatted_vendor_citation_in_old_form_is_refused(tmp_path, monkeypatch, citation):
    # On 62f873b the free-text scan reads a corrupted host and clears the flag; the
    # structured form refuses the old free-text citation (no source_url).
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _old_form(rd, repd, f"{citation} 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


@pytest.mark.parametrize("url", [
    "https://eodhd.com",
    "https://www.eodhd.com/x",
    "https://EODHD.com",
    "[EODHD](https://eodhd.com)",
    "(https://eodhd.com)",
    "https://eodhd.com,",
])
def test_x1_structured_vendor_source_url_is_refused(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_x1_issuer_source_url_passes_both_gates(tmp_path, monkeypatch):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example/notice"))
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_x1_old_free_text_form_without_source_url_is_refused(tmp_path, monkeypatch):
    # A valid issuer citation in the old free-text form, with no source_url, is refused.
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _old_form(rd, repd, f"https://issuer.example/notice 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_x1_guard_refuses_a_structured_vendor_source_url(tmp_path, monkeypatch, capsys):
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
    # Swap the structured source_url to the vendor's own host; the guard re-verifies.
    res = repo / "prereg" / "base-trend-001.resolutions.toml"
    res.write_text(res.read_text().replace(f'source_url = "{good_url}"',
                                           'source_url = "https://eodhd.com"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


@pytest.mark.parametrize("url", [
    "https://eodhd.com", "https://www.eodhd.com/x", "https://EODHD.com",
    "[EODHD](https://eodhd.com)", "(https://eodhd.com)", "https://eodhd.com,",
    "https://user@eodhd.com", "http://issuer.example/x", "https://issuer.example /x",
    "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf", "",
])
def test_x1_validate_source_url_refuses_bad(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


def test_x1_validate_source_url_accepts_an_issuer_host():
    from trada_fetch.source_url import validate_source_url
    host = validate_source_url("https://issuer.example/notice", vendor_hosts=("eodhd.com",),
                               fee_host="files.alpaca.markets")
    assert host == "issuer.example"


@pytest.mark.parametrize("url", [
    "https://eodhd.com./x",
    "https://www.eodhd.com./x",
    "https://.eodhd.com/x",
    "https://127.0.0.1/x",
    "https://eodhd..com/x",
    "https://-eodhd.com/x",
    "https://eodhd-.com/x",
])
def test_x1_validate_source_url_refuses_dot_hyphen_and_ip_hosts(url):
    from trada_fetch.source_url import validate_source_url, SourceUrlError
    with pytest.raises(SourceUrlError):
        validate_source_url(url, vendor_hosts=("eodhd.com",), fee_host="files.alpaca.markets")


@pytest.mark.parametrize("url", [
    "https://eodhd.com./x",
    "https://www.eodhd.com./x",
    "https://.eodhd.com/x",
    "https://127.0.0.1/x",
])
def test_x1_trailing_dot_and_ip_source_url_is_refused_at_snapshot(tmp_path, monkeypatch, url):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url=url))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_x1_trailing_dot_vendor_source_url_is_refused_at_the_guard(tmp_path, monkeypatch, capsys):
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
    res.write_text(res.read_text().replace(f'source_url = "{good_url}"',
                                           'source_url = "https://eodhd.com./x"'))
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert not books
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


def test_x1_issuer_source_url_passes_the_guard(tmp_path, monkeypatch, capsys):
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research)
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example/notice"))
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 0, (code, o, e)


# --- X2: abbreviated long options are off; parsing and refusal use the same names -----

def test_x2_abbreviated_window_missing_pair_records_one_failure(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    monkeypatch.chdir(repo)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    ledger = Ledger(research, SystemClock())
    n = len(ledger.records())
    code = main(["--config", str(repo / "config" / "trada.toml"), "backtest",
                 "--prereg", str(repo / "prereg" / APPROVED), "--win", "train-1", "--pair"])
    assert code == 64
    refused, starts = _refused_records(ledger, n)
    assert len(refused) == 1 and not starts


# --- X3: V20 names declaration-date coverage of dividends and splits back to 2005 -----

def test_x3_v20_topic_names_dividend_and_split_declaration_dates(tmp_path, monkeypatch):
    p = load_registration(REPO / "prereg" / APPROVED)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    import json
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    topic = report["source_facts"]["V20"]["topic"].lower()
    assert "declaration" in topic and "dividend" in topic and "split" in topic and "2005" in topic


# --- X4: full dividend identity, approved registration object, check-6 references -----

def test_x4_two_equal_distributions_need_their_own_confirmations(tmp_path, monkeypatch):
    from dataclasses import replace
    from trada.data.events import Dividend
    from trada.data.cache import event_content_digest, events_to_rows
    ex = date(2006, 3, 15)

    class TwoEqual(_SyntheticSource):
        def fetch_events(self, s, start, end):
            if s != "SPY":
                return (), ()
            a = Dividend(s, ex, D(20), date(2006, 3, 30),
                         announced_on=date(2006, 3, 1), evidence_kind="date_only")
            b = Dividend(s, ex, D(20), date(2006, 3, 31),
                         announced_on=date(2006, 3, 1), evidence_kind="date_only")
            return (a, b), ()

        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "SPY":
                return bars
            factor = 1 + D(40) / next(b.close for b in bars if b.day == ex)
            return tuple(replace(b, vendor_adj_close=b.close * (factor if b.day >= ex else 1))
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = TwoEqual(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    pd = repo / "prereg"
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, pd, cache, research)
    flags = [i for i in res["report"].issues
             if i.is_flag and i.check == 3 and i.detail.startswith("dividend above")]
    assert len(flags) == 2, [i.detail for i in flags]
    # The full event identity makes the two equal distributions distinct observations.
    assert flags[0].record_digest != flags[1].record_digest
    a, b = src.fetch_events("SPY", ex, ex)[0]
    a_hash = event_content_digest(events_to_rows((a,), (), ()))
    sha = _issuer_copy(research, b"SPY pays USD 20 per share, pay date 2006-03-30.")
    _append(repo, _confirmation_toml(flags[0].record_digest, a_hash,
                                     independent_source=f"issuer notice 2026-12-08 sha256:{sha}",
                                     source_url="https://issuer.example/notice"))
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)  # the second equal distribution still blocks


def test_x4_fetch_uses_the_approved_registration_object(tmp_path, monkeypatch):
    import trada.prereg as prereg_mod
    repo, research, p = _env(tmp_path, monkeypatch)
    # The authorization step returns the approved object; fetch must use it and never
    # reopen the file. A reopen after approval raises (review 5).
    monkeypatch.setattr(trada_fetch, "_prerequisites", lambda *a, **k: ([], p))

    def boom(*a, **k):
        raise AssertionError("fetch reopened the registration file after approval")

    monkeypatch.setattr(prereg_mod, "load_registration", boom)
    assert trada_fetch.main("bars", source_obj=_SyntheticSource(p)) == 0


def test_x4_check6_requires_finite_positive_event_references():
    from trada.data.bars import regular_bar, History
    from trada.data.events import Dividend
    from trada.data.quality import run_quality_checks
    p = load_registration(REPO / "prereg" / APPROVED)
    days = CAL.sessions_between(date(2006, 1, 3), date(2006, 1, 10))[:4]
    div = D(1)
    ex = days[2]
    # The local forward adjusted close is 100, 100, 101, 101. The vendor references match
    # it, except the event date and the session before are both negative: their ratio is
    # positive and matches, so 62f873b passes check 6 (SME 5).
    vadj = [D(100), D(-100), D(-101), D(101)]
    bars = tuple(regular_bar(d, D(100), D(100), D(100), D(100), D(1000), v)
                 for d, v in zip(days, vadj))
    dividend = Dividend("AAA", ex, div, date(2006, 1, 20),
                        announced_on=days[0], evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars},
                   dividends={"AAA": (dividend,)})
    rep = run_quality_checks(hist, p.quality, required_start=days[0], required_end=days[-1],
                             required_symbols=("AAA",))
    assert any(i.check == 6 for i in rep.issues), [i.detail for i in rep.issues]