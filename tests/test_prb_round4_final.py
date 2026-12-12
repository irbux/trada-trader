"""PR B final round (owner decision 2026-12-10): a test for every coordinator ruling
L-1 to L-9 and the should-fixes. Each test fails on 802cd2d (the rejected round-3 head)
and passes on the corrected code. The cases mirror the review and SME probes.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
from datetime import date
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

import pytest

import trada_fetch
from trada.cli import main
from trada.prereg import load_registration, load_resolutions
from trada.research import runner
from trada.research.ledger import Ledger
from trada.clock import SystemClock
from trada_fetch.source import EodhdSource, FakeOpener
from tests.support.backtest import calendar
from tests.test_review_round5_research import _fetch_env, _field_evidence, _SyntheticSource
from tests.test_research_cli import CONFIG
from tests.test_prb_sealing import _delivery, _commit, _entry_block, START, END, CUTOFF

CAL = calendar()
REPO = Path(__file__).resolve().parent.parent


def _env(tmp_path, monkeypatch):
    repo, research = _fetch_env(tmp_path, monkeypatch)
    p = load_registration(repo / "prereg" / "base-trend-001.toml")
    monkeypatch.setenv("TRADA_FIELD_EVIDENCE", str(_field_evidence(research, p)))
    return repo, research, p


def _capture(fn, *a, **kw):
    o, e = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(o), contextlib.redirect_stderr(e):
        rc = fn(*a, **kw)
    return rc, o.getvalue(), e.getvalue()


def _bars(src, *, adapter=True):
    kw = {"start": START, "end": END} if adapter else {}
    return _capture(trada_fetch.main, "bars", source_obj=src, **kw)


def _snapshot(src):
    return _capture(trada_fetch.main, "snapshot", source_obj=src)


def _authorize(repo, out):
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    h = vf.read_text() if vf.exists() else 'schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
    vf.write_text(h + _entry_block(out))
    _commit(repo, "vintage")
    return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()


def _guarded(repo, monkeypatch, capsys, *, variant="all", config=None, reg=None, pair=None):
    monkeypatch.chdir(repo)
    argv = ["--config", str(config or repo / "config" / "trada.toml"), "backtest",
            "--prereg", str(reg or repo / "prereg" / "base-trend-001.toml"),
            "--window", "train-1", "--variant", variant, "--json"]
    if pair:
        argv += ["--pair", pair]
    books = []
    true_run = runner.run_backtest

    def observe(*a, **kw):
        r = true_run(*a, **kw)
        books.append(r)
        return r

    with patch.object(runner, "run_backtest", side_effect=observe):
        code = main(argv)
    cap = capsys.readouterr()
    return code, cap.out, cap.err, books


def _accepted(tmp_path, monkeypatch, src, *, adapter=True):
    """Fetch, snapshot and commit a clean vintage; return (repo, research, p, head)."""
    repo, research, p = _env(tmp_path, monkeypatch)
    rc, out, err = _bars(src, adapter=adapter)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 0, (rc, out, err)
    head = _authorize(repo, out)
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    return repo, research, p, head


# --- L-1: the strategy signal sees a distribution only when its terms are known ------

def _div_delivery(p, amount, notice, ex=date(2006, 2, 28)):
    # A sawtooth price path rebalances often, so the signal is marginal near the ex-date
    # and an undisclosed amount can change an order (the SME probe 1 path).
    from trada.data.quality import SHV_INCEPTION
    symbols = list(p.symbols) + [p.risk_free_proxy]
    replies = {}
    base = "https://eodhd.com/api"
    for offset, symbol in enumerate(symbols):
        sym_start = SHV_INCEPTION if symbol == p.risk_free_proxy else START
        # SHV's first trading session is 2007-01-11 (item 16); the vendor delivers no bar
        # before it, though the fetch requests from the inception 2007-01-05.
        delivery_start = date(2007, 1, 11) if symbol == p.risk_free_proxy else START
        days = CAL.sessions_between(delivery_start, END)
        rows = []
        for t, day in enumerate(days):
            price = D(100) + D(t % 7) * D("0.5") + D(offset) * D("0.01")
            rows.append({"date": day.isoformat(), "open": str(price), "high": str(price + 1),
                         "low": str(price - 1), "close": str(price), "volume": "1000",
                         "adjusted_close": str(price)})
        replies[f"{base}/eod/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = \
            json.dumps(rows).encode()
        div = []
        if symbol == "SPY":
            div = [{"declarationDate": notice.isoformat(), "recordDate": "2006-03-02",
                    "paymentDate": "2006-03-15", "currency": "USD",
                    "unadjustedValue": str(amount), "date": ex.isoformat()}]
        replies[f"{base}/div/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = \
            json.dumps(div).encode()
        replies[f"{base}/splits/{symbol}?from={sym_start.isoformat()}&to={END.isoformat()}&fmt=json"] = b"[]"
    return EodhdSource(FakeOpener(replies))


def test_l1_late_notice_does_not_change_an_earlier_order(tmp_path, monkeypatch, capsys):
    # Same OHLCV; the SPY ex-date is 2006-02-28, the notice 2006-03-08. Orders decided
    # before the notice must be equal for amount 0 and 0.08 (the terms are not yet known).
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    notice, ex = date(2006, 3, 8), date(2006, 2, 28)
    sigs = []
    for tag, amount in [("zero", D(0)), ("late", D("0.08"))]:
        repo, research, p, head = _accepted(tmp_path / tag, monkeypatch,
                                            _div_delivery(p, amount, notice, ex))
        code, o, e, books = _guarded(repo, monkeypatch, capsys)
        assert code == 0, (code, o, e)
        before = [(t.day.isoformat(), t.symbol, t.side, str(t.qty))
                  for b in books for t in b.trades if t.day < notice]
        before += [(r["day"], r["symbol"], r["side"], str(r["qty"]))
                   for b in books for r in b.unfilled_orders
                   if date.fromisoformat(r["day"]) < notice]
        sigs.append(sorted(before))
    assert sigs[0] == sigs[1]


# --- L-2: an undatable training action stops; non-cash / due-bill stops --------------

def test_l2_undatable_training_dividend_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    replies = src._opener.responses
    event = {"declarationDate": "2008-01-10", "recordDate": "2008-01-15",
             "paymentDate": "2008-01-30", "currency": "USD", "unadjustedValue": "0.08", "date": None}
    for url in list(replies):
        if "/div/SPY?" in url:
            replies[url] = json.dumps([event]).encode()
    rc, out, err = _bars(EodhdSource(FakeOpener(replies)))
    assert rc == 64, (rc, out, err)
    assert not (research / "snapshots" / "vintage-1").exists()


def test_l2_noncash_due_bill_dividend_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    replies = src._opener.responses
    event = {"declarationDate": "2006-03-08", "recordDate": "2006-03-02",
             "paymentDate": "2006-03-15", "currency": "USD", "unadjustedValue": "0.08",
             "date": "2006-02-28", "distribution_type": "non_cash", "due_bill": True}
    for url in list(replies):
        if "/div/SPY?" in url:
            replies[url] = json.dumps([event]).encode()
    rc, out, err = _bars(EodhdSource(FakeOpener(replies)))
    assert rc == 64, (rc, out, err)


# --- L-3: check 7 needs a vendor reference at the period boundaries ------------------

def _drop_adj(p, *, only_last=False):
    src = _delivery(p)
    replies = src._opener.responses
    for url in list(replies):
        if "/eod/SPY?" in url:
            rows = json.loads(replies[url])
            for row in rows:
                if only_last:
                    if row["date"] == CUTOFF.isoformat():
                        row.pop("adjusted_close", None)
                elif row["date"] <= CUTOFF.isoformat():
                    row.pop("adjusted_close", None)
            replies[url] = json.dumps(rows).encode()
    return EodhdSource(FakeOpener(replies))


def test_l3_missing_all_adjusted_closes_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _drop_adj(p)
    rc, out, err = _bars(src)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


def test_l3_missing_last_adjusted_close_stops(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _drop_adj(p, only_last=True)
    rc, out, err = _bars(src)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


# --- L-4: the vendor cannot confirm its own price; a dividend binds its event row ----

def test_l4_vendor_host_is_not_an_independent_source(tmp_path, monkeypatch):
    from tests.test_prb_confirmations import _setup_flag, _issuer_copy, _confirmation_toml, _append
    repo, research, src, p, rd, repd, close = _setup_flag(tmp_path, monkeypatch)
    sha = _issuer_copy(research, b"Another copy of the vendor daily data; no independent observation.")
    _append(repo, _confirmation_toml(rd, repd,
                                     independent_source=f"https://eodhd.com/api/eod/SPY 2026-12-08 sha256:{sha}"))
    assert trada_fetch.main("check", source_obj=src) == 64
    assert trada_fetch.main("snapshot", source_obj=src) == 64


def test_l4_dividend_confirmation_binds_the_event_row(tmp_path, monkeypatch):
    from trada.data.events import Dividend
    from trada.data.cache import bar_to_row, bar_content_digest, event_content_digest, events_to_rows
    from dataclasses import replace
    from tests.test_prb_confirmations import _issuer_copy, _confirmation_toml, _append
    ex = date(2006, 3, 15)

    class LargeDividend(_SyntheticSource):
        def __init__(self, p):
            super().__init__(p)
            self.pay = date(2006, 3, 30)
            self.event_amount = D(20)

        def fetch_events(self, s, start, end):
            if s != "SPY":
                return (), ()
            return (Dividend(s, ex, self.event_amount, self.pay,
                             announced_on=date(2006, 3, 1), evidence_kind="date_only"),), ()

        def fetch_bars(self, s, start, end):
            bars = super().fetch_bars(s, start, end)
            if s != "SPY":
                return bars
            factor = 1 + self.event_amount / next(b.close for b in bars if b.day == ex)
            return tuple(replace(b, vendor_adj_close=b.close * (factor if b.day >= ex else 1))
                         for b in bars)

    repo, research, p = _env(tmp_path, monkeypatch)
    src = LargeDividend(p)
    rc, out, err = _bars(src, adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(src)
    assert rc == 64  # the large dividend flag blocks before any confirmation
    pd = repo / "prereg"
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    res = trada_fetch._check_generation(p, pd, cache, research)
    flags = res["blocking"]
    assert len(flags) == 1, [i.detail for i in flags]
    rd = flags[0].record_digest
    bar = res["history"].bar_on("SPY", ex)
    bar_hash = bar_content_digest([bar_to_row(bar)])
    event_hash = event_content_digest(events_to_rows(*src.fetch_events("SPY", ex, ex), ()))
    assert bar_hash != event_hash
    sha = _issuer_copy(research, b"SPY pays USD 20 per share March 30 on the March 15 2006 ex-date.")
    # The replacement hashes the price bar, not the event row: it must NOT clear the flag.
    _append(repo, _confirmation_toml(rd, bar_hash,
                                     independent_source=f"https://issuer.example/2006-notice 2026-12-08 sha256:{sha}"))
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)
    # Moving the payment date changes the event row; the same confirmation stays blocking.
    src.pay = date(2011, 2, 15)
    new_hash = event_content_digest(events_to_rows(*src.fetch_events("SPY", ex, ex), ()))
    assert new_hash != event_hash
    rc, out, err = _snapshot(src)
    assert rc == 64, (rc, out, err)


# --- L-5: a finalized owner entry and the run's registration -------------------------

def test_l5_printed_vintage_template_is_refused(tmp_path, monkeypatch, capsys):
    repo, research, p = _env(tmp_path, monkeypatch)
    rc, out, err = _bars(_delivery(p))
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_delivery(p))
    assert rc == 0, (rc, out, err)
    vf = repo / "prereg" / "base-trend-001.vintages.toml"
    # The printed template, unchanged: <owner>, <YYYY-MM-DD>, <owner reason>.
    vf.write_text('schema = "trada/prereg-vintages/1"\nregistration = "base-trend-001"\n'
                  + out[out.index("[[entry]]"):])
    _commit(repo, "template vintage")
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, capture_output=True,
                          text=True, check=True).stdout.strip()
    monkeypatch.setenv("TRADA_CODE_COMMIT", head)
    monkeypatch.setenv("TRADA_RESEARCH_DIR", str(research))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "template" in e or "accepted_on" in e or "accepted_by" in e


def test_l5_report_registration_must_match_the_run(tmp_path, monkeypatch, capsys):
    import trada_fetch.acceptance as acc
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    true_build = acc.build_acceptance_report

    def wrong_registration(*a, **kw):
        doc = true_build(*a, **kw)
        # Name another registration's hash. The report, the vintage entry and the ledger
        # receipt are all sealed over this same doc, so only the registration check catches it.
        doc["registration"] = {"id": doc["registration"]["id"], "sha256": "sha256:" + "0" * 64}
        return doc

    monkeypatch.setattr(acc, "build_acceptance_report", wrong_registration)
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "different registration" in e


# --- L-6: every real-run refusal records an attempt; the runner is unlabeled ---------

def test_l6_preflight_refusals_record_one_failure_each(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    ledger = Ledger(research, SystemClock())
    cases = [("variant", {"variant": "7"}),
             ("pair", {"pair": "1.0"}),
             ("reg", {"reg": repo / "prereg" / "typo.toml"}),
             ("config", {"config": repo / "config" / "typo.toml"})]
    for tag, kw in cases:
        n = len(ledger.records())
        code, o, e, books = _guarded(repo, monkeypatch, capsys, **kw)
        assert code == 64, (tag, code, o, e)
        new = ledger.records()[n:]
        refused = [r for r in new if r["type"] == "run_failed" and r["data"].get("refused")]
        assert len(refused) == 1, (tag, [(r["type"], r["data"]) for r in new])
        assert refused[0]["data"].get("sequence") is None
        assert "variant" in refused[0]["data"] and "window" in refused[0]["data"]


def test_l6_real_run_requires_the_image_commit(tmp_path, monkeypatch, capsys):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    monkeypatch.delenv("TRADA_CODE_COMMIT", raising=False)
    code, o, e, books = _guarded(repo, monkeypatch, capsys, variant="1")
    assert code == 64, (code, o, e)
    assert "image commit" in e


def test_l6_programmatic_real_window_is_unlabeled(tmp_path):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    from trada.config import load_limits
    from trada.data.bars import History
    limits, _ = load_limits(REPO / "config" / "limits.toml")
    fake = _SyntheticSource(p)
    hist = History(calendar=runner.load_default_calendar(), start=p.history_start,
                   bars={s: fake.fetch_bars(s, p.history_start, CUTOFF)
                         for s in (*p.symbols, p.risk_free_proxy)})
    doc, _ = runner.run_real_window(p, limits, p.sizing, hist.calendar, history=hist, variant=1)
    assert doc["source"] != "eodhd"
    assert doc.get("real_data") is False


# --- L-7: later rows never affect acceptance -----------------------------------------

def test_l7_later_file_damage_does_not_change_acceptance(tmp_path, monkeypatch, capsys):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _delivery(p)
    assert trada_fetch.main("bars", source_obj=src, start=START, end=END) == 0
    assert trada_fetch.main("check", source_obj=src) == 0
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    late = next((cache / "v1" / "eodhd" / "generations" / "g1" / "later").glob("SPY.json"))
    with late.open("ab") as f:
        f.write(b" ")
    assert trada_fetch.main("check", source_obj=src) == 0
    assert trada_fetch.main("snapshot", source_obj=src) == 0


def test_l7_old_format_later_termination_is_unread(tmp_path, monkeypatch, capsys):
    from trada.data.cache import GenerationMeta, write_generation
    from trada.data.events import Termination
    repo, research, p = _env(tmp_path, monkeypatch)
    cal = runner.load_default_calendar()
    src = _SyntheticSource(p)
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    dates = cal.sessions_between(p.history_start, date(2011, 2, 4))
    bars = {s: src.fetch_bars(s, p.history_start, dates[-1]) for s in (*p.symbols, p.risk_free_proxy)}
    meta = GenerationMeta(p.data_source, p.data_plan, "2026-12-08", "2026-12-10T18:00:00Z",
                          CUTOFF.isoformat(), cal.name, cal.version, cal.sha256)
    for n, terms in [(1, {}), (2, {"SPY": Termination("SPY", date(2011, 2, 4), D(25))})]:
        write_generation(cache, f"g{n}", meta, bars=bars, terminations=terms)
        for cmd in ("check", "snapshot"):
            code = main(["fetch", cmd])
            cap = capsys.readouterr()
            assert code == 0, (n, cmd, code, cap.out, cap.err)
            assert "2011-02-04" not in cap.out  # the withheld date is never printed


# --- L-8: the removed inline replacement table is an unknown field -------------------

def test_l8_inline_replacement_table_is_rejected(tmp_path):
    res = REPO / "prereg" / "base-trend-001.resolutions.toml"
    text = res.read_text() + ('\n[[entry]]\nkind = "confirm_reported_value"\n'
                              'record_digest = "sha256:' + "a" * 64 + '"\n'
                              'independent_source = "https://issuer.example 2026-12-08 sha256:' + "b" * 64 + '"\n'
                              'reviewer = "qa"\nreplacement_digest = "sha256:' + "c" * 64 + '"\nauthor = "irbux"\n'
                              '[entry.replacement]\nsymbol = "SPY"\nex_date = "2015-06-01"\nkind = "split"\nnew = "2"\nold = "1"\n')
    target = tmp_path / "resolutions.toml"
    target.write_text(text)
    with pytest.raises(Exception) as exc:
        load_resolutions(target)
    assert "replacement" in str(exc.value)


# --- L-9: one operative config across init, preview, snapshot and run ----------------

def test_l9_missing_sizing_table_stops_fetch(tmp_path, monkeypatch):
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


def test_l9_preview_honors_the_selected_config(tmp_path, monkeypatch, capsys):
    repo, research, p = _env(tmp_path, monkeypatch)
    src = _SyntheticSource(p)
    assert trada_fetch.main("bars", source_obj=src) == 0
    other = repo / "config" / "mistyped.toml"
    other.write_text((repo / "config" / "trada.toml").read_text().replace("headroom = 0.01", "headroom = 0.02"))
    monkeypatch.chdir(repo)
    code = main(["--config", str(other), "fetch", "check"])
    cap = capsys.readouterr()
    assert code == 64, (code, cap.out, cap.err)


# --- Should-fix: check 2 on the delivered order; field evidence; source facts --------

def test_shouldfix_swapped_vendor_rows_stop_fetch(tmp_path, monkeypatch):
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


def test_shouldfix_fee_url_is_not_field_evidence(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    for f in ev["fields"].values():
        f["address"] = "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf"
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)


def test_shouldfix_integer_coverage_end_fails_cleanly(tmp_path, monkeypatch):
    repo, research, p = _env(tmp_path, monkeypatch)
    ev_path = Path(os.environ["TRADA_FIELD_EVIDENCE"])
    ev = json.loads(ev_path.read_text())
    ev["range_end"] = 20261204
    ev_path.write_text(json.dumps(ev))
    rc, out, err = _bars(_SyntheticSource(p), adapter=False)
    assert rc == 0, (rc, out, err)
    rc, out, err = _snapshot(_SyntheticSource(p))
    assert rc == 64, (rc, out, err)  # a field-evidence refusal, not an internal exit 1


def test_shouldfix_acceptance_report_carries_source_facts(tmp_path, monkeypatch):
    p = load_registration(REPO / "prereg" / "base-trend-001.toml")
    repo, research, p, head = _accepted(tmp_path, monkeypatch, _delivery(p))
    report = json.loads((research / "snapshots" / "vintage-1" / "report.json").read_text())
    facts = report["source_facts"]
    for key in ("V9", "V13", "V14", "V15", "V17", "V20"):
        assert key in facts
        assert facts[key]["outstanding_limits"]
        assert facts[key]["topic"]
    # The labels must carry the design B.2 meaning, not only a topic string (review 4).
    assert "capital" in facts["V14"]["topic"].lower()
    assert "payment-date" in facts["V15"]["topic"].lower() and "2005" in facts["V15"]["topic"]
    assert "volume" in facts["V17"]["topic"].lower() and "adjusted_close" in facts["V17"]["topic"]
    # V20 names declaration-date coverage of both dividends and splits back to 2005 (X3).
    assert "declaration" in facts["V20"]["topic"].lower()
    assert "dividend" in facts["V20"]["topic"].lower() and "split" in facts["V20"]["topic"].lower()
    assert "2005" in facts["V20"]["topic"]
    assert "pay date" in facts["V15"]["registered_statement"]
    assert facts["V17"]["registered_statement"] == p.raw["data"]["adjustment"]