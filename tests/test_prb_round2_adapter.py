"""PR B round 2: vendor adapter hardening (re-review finding 12).

Each test fails on the restored step-5 code (93c79c5) and passes after the fix.
"""

from __future__ import annotations

import json
from datetime import date
from decimal import Decimal as D

import pytest

from trada_fetch.source import EodhdSource, FakeOpener, SourceError

EOD = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-03&fmt=json"


def _row(day="2005-01-03", **kw):
    base = {"date": day, "open": "100", "high": "101", "low": "99", "close": "100",
            "volume": "1000"}
    base.update(kw)
    return base


def test_f12_adapter_sends_the_environment_credential(monkeypatch):
    monkeypatch.setenv("EODHD_API_TOKEN", "secret-token-123")
    url = EOD + "&api_token=secret-token-123"
    opener = FakeOpener({url: json.dumps([_row()]).encode()})
    bars = EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    assert bars[0].close == D(100)
    assert opener.calls == [url]  # the paid-plan credential is sent from the environment


def test_f12_adapter_refuses_an_out_of_range_returned_date():
    opener = FakeOpener({EOD: json.dumps([_row(day="2005-01-04")]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))


def test_f12_adapter_refuses_a_non_session_returned_date():
    url = "https://eodhd.com/api/eod/AAA?from=2005-01-03&to=2005-01-09&fmt=json"
    # 2005-01-08 is a Saturday: in range but not an exchange session.
    opener = FakeOpener({url: json.dumps([_row(day="2005-01-08")]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 9))


def test_f12_missing_volume_with_no_price_is_a_data_error_not_no_trade():
    row = {"date": "2005-01-03", "open": "", "high": "", "low": "", "close": "", "volume": ""}
    opener = FakeOpener({EOD: json.dumps([row]).encode()})
    with pytest.raises(SourceError):
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))


def test_f12_explicit_zero_volume_is_a_no_trade_session():
    row = {"date": "2005-01-03", "open": "", "high": "", "low": "", "close": "", "volume": "0"}
    opener = FakeOpener({EOD: json.dumps([row]).encode()})
    bars = EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    assert bars[0].bar_class == "no_trade"


def test_f12_error_output_hides_the_credential_and_url(monkeypatch):
    monkeypatch.setenv("EODHD_API_TOKEN", "secret-token-123")
    opener = FakeOpener({})  # no response: the opener fails on the token-bearing URL
    with pytest.raises(SourceError) as exc:
        EodhdSource(opener).fetch_bars("AAA", date(2005, 1, 3), date(2005, 1, 3))
    message = str(exc.value)
    assert "secret-token-123" not in message
    assert "api_token" not in message
    assert "https://" not in message