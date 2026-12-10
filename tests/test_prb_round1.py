"""PR B regression tests: deferred follow-ups and real-data findings.

Each test targets an item of the PR B brief and fails without its fix.
"""

from __future__ import annotations

import json
import tempfile
from datetime import date
from decimal import Decimal as D
from pathlib import Path

import pytest

from trada.data.bars import Bar, History, regular_bar
from trada.data.events import Dividend
from trada.data.quality import run_quality_checks
from trada_fetch.source import EodhdSource, FakeOpener, SourceError
from tests.support.backtest import calendar, make_prereg

CAL = calendar()
REPO = Path(__file__).resolve().parent.parent
SYMBOLS = ["SPY", "IJR", "EFA", "EEM", "IYR", "IEF", "TLT", "LQD", "GLD"]


# --- F-1: the adjustment check covers an event on a no-trade day ------------------

def test_f1_no_trade_event_day_raises_an_adjustment_issue():
    # A dividend whose ex-date is a no_trade bar has no close to compare. The check
    # must flag the missing vendor adjustment evidence, not pass silently (F-1).
    days = CAL.sessions_between(date(2005, 1, 3), date(2005, 1, 31))
    ex = date(2005, 1, 10)
    bars = tuple(Bar(d, "no_trade") if d == ex else regular_bar(d, D(100), D(100), D(100), D(100))
                 for d in days)
    div = Dividend("AAA", ex, D(1), pay_date=date(2005, 1, 15),
                   announced_on=date(2005, 1, 3), evidence_kind="date_only")
    hist = History(calendar=CAL, start=days[0], bars={"AAA": bars}, dividends={"AAA": (div,)})
    report = run_quality_checks(hist, make_prereg().quality, required_start=days[0],
                                required_end=days[-1], required_symbols=("AAA",))
    assert any(i.check == 6 and i.day == ex for i in report.issues)


# --- F-4: a request wholly outside the calendar exits 7, not 1 --------------------

def test_f4_request_wholly_before_the_calendar_exits_data_error(tmp_path, capsys):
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


# --- S3: the adapter reads the as-paid dividend amount, not the restated value ----

def test_s3_adapter_uses_the_unrestated_dividend_amount():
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


def test_s3_adapter_rejects_a_non_usd_dividend_currency():
    div_url = "https://eodhd.com/api/div/AAA?from=2005-01-03&to=2005-01-31&fmt=json"
    split_url = "https://eodhd.com/api/splits/AAA?from=2005-01-03&to=2005-01-31&fmt=json"
    rows = [{"date": "2005-01-10", "unadjustedValue": "1.00", "currency": "EUR"}]
    opener = FakeOpener({div_url: json.dumps(rows).encode(), split_url: b"[]"})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_events("AAA", date(2005, 1, 3), date(2005, 1, 31))


# --- finding 17: a ledger completion must reference its actual start --------------

def test_f17_completion_without_a_start_fails_verification(tmp_path):
    from datetime import datetime, timezone
    from trada.clock import FixedClock
    from trada.research.ledger import Ledger, init_ledger
    from trada.canonical import canonical_dumps, hash_canonical
    clock = FixedClock(datetime(2026, 12, 10, tzinfo=timezone.utc))
    init_ledger(tmp_path, clock, "base-trend-001", "sha256:reg")
    ledger = Ledger(tmp_path, clock)
    report = {"schema": "trada/backtest-report/1", "variant": 1}
    rdir = tmp_path / "reports" / "99"
    rdir.mkdir(parents=True)
    (rdir / "report.json").write_text(canonical_dumps(report))
    # A completion for start 99, which never happened, must fail (finding 17).
    ledger.append("run_completed", {"sequence": 99, "report_digest": hash_canonical(report)})
    ok, detail = ledger.verify_reports(tmp_path / "reports")
    assert not ok and "no run_started" in detail