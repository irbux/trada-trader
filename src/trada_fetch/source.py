"""The source interface and adapters (design C.2).

One protocol ``Source`` with name, data_host, fetch_bars and fetch_events. Each
vendor is one adapter that sends requests to its one data host and to no other
host, on the initial request and on every redirect. It never calls a trading
endpoint. The client takes an injected opener, so tests use a fake. All adapters
write the same cache format.
"""

from __future__ import annotations

import json
import urllib.request
from datetime import date
from decimal import Decimal
from typing import Callable, Protocol

from trada.data.bars import Bar
from trada.data.events import Dividend, Split

Opener = Callable[[str], bytes]


class Source(Protocol):
    name: str
    data_host: str

    def fetch_bars(self, symbol: str, start: date, end: date) -> tuple[Bar, ...]: ...

    def fetch_events(self, symbol: str, start: date, end: date) -> tuple[tuple[Dividend, ...], tuple[Split, ...]]: ...


class SourceError(ValueError):
    """A source request is not allowed or failed."""


def _host_of(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0]


class _CheckedRedirect(urllib.request.HTTPRedirectHandler):
    """Verify the permitted host on every redirect, not only the first request (R8)."""

    def __init__(self, data_host: str) -> None:
        self.data_host = data_host

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://") or _host_of(newurl) != self.data_host:
            raise SourceError(f"redirect to {newurl!r} is not the permitted data host")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _https_opener(url: str) -> bytes:
    if not url.startswith("https://"):
        raise SourceError("only HTTPS is allowed")
    with urllib.request.urlopen(url, timeout=30) as response:  # noqa: S310 (HTTPS only)
        return response.read()


class _Adapter:
    """An adapter sends requests to its one data host only."""

    name = "base"
    data_host = ""

    def __init__(self, opener: Opener | None = None) -> None:
        if opener is None:
            checked = urllib.request.build_opener(_CheckedRedirect(self.data_host))
            self._opener = lambda url: checked.open(url, timeout=30).read()
        else:
            self._opener = opener

    def _get(self, url: str) -> bytes:
        if not url.startswith("https://"):
            raise SourceError("only HTTPS is allowed")
        if _host_of(url) != self.data_host:
            raise SourceError(f"{self.name}: request to {_host_of(url)!r} is not its data host {self.data_host!r}")
        return self._opener(url)


def _classify_bar(row: dict) -> Bar:
    """Give each bar one class by the documented representation (C.2, R8).

    A regular bar needs open, high, low and close. A session with volume and no
    eligible open is no_eligible_price; a session with no regular trade is
    no_trade. A missing field with no explanation is a data error.
    """
    day = date.fromisoformat(row["date"])

    def dec(name: str) -> Decimal | None:
        value = row.get(name)
        if value in (None, ""):
            return None
        return Decimal(str(value))

    open_, high, low, close = dec("open"), dec("high"), dec("low"), dec("close")
    volume = dec("volume") or Decimal(0)
    adj = dec("adjusted_close")
    if open_ is not None and close is not None:
        if high is None or low is None:
            raise SourceError(f"{day}: a regular bar needs high and low")
        return Bar(day, "regular", open_, high, low, close, volume, adj)
    if open_ is not None and close is None:
        raise SourceError(f"{day}: an eligible open with no close is a data error")
    if volume > 0:
        return Bar(day, "no_eligible_price", None, None, None, None, volume, adj)
    return Bar(day, "no_trade", None, None, None, None, volume, adj)


class EodhdSource(_Adapter):
    """The EODHD adapter. Plan: EOD Historical Data: All World."""

    name = "eodhd"
    data_host = "eodhd.com"

    def fetch_bars(self, symbol: str, start: date, end: date) -> tuple[Bar, ...]:
        url = (f"https://{self.data_host}/api/eod/{symbol}"
               f"?from={start.isoformat()}&to={end.isoformat()}&fmt=json")
        rows = json.loads(self._get(url).decode("utf-8"))
        return tuple(_classify_bar(row) for row in rows)

    def fetch_events(self, symbol: str, start: date, end: date):
        url = (f"https://{self.data_host}/api/div/{symbol}"
               f"?from={start.isoformat()}&to={end.isoformat()}&fmt=json")
        rows = json.loads(self._get(url).decode("utf-8"))
        divs: list[Dividend] = []
        for row in rows:
            announced = row.get("declarationDate") or row.get("announced_on")
            # The as-traded book uses the historical amount as paid on the ex-date
            # basis, not the vendor value restated for later splits (S3). EODHD
            # documents it in unadjustedValue and the payment currency in currency.
            currency = row.get("currency")
            if currency is not None and currency != "USD":
                raise SourceError(f"{symbol}: dividend currency {currency!r} is not USD")
            amount = row.get("unadjustedValue")
            if amount is None:
                raise SourceError(f"{symbol}: dividend has no unadjustedValue (as-paid amount)")
            divs.append(Dividend(
                symbol, date.fromisoformat(row["date"]), Decimal(str(amount)),
                date.fromisoformat(row["paymentDate"]) if row.get("paymentDate") else None,
                date.fromisoformat(row["recordDate"]) if row.get("recordDate") else None,
                date.fromisoformat(announced) if announced else None,
                "date_only" if announced else None))
        surl = (f"https://{self.data_host}/api/splits/{symbol}"
                f"?from={start.isoformat()}&to={end.isoformat()}&fmt=json")
        srows = json.loads(self._get(surl).decode("utf-8"))
        splits: list[Split] = []
        for row in srows:
            new, old = str(row["split"]).split("/")
            splits.append(Split(symbol, date.fromisoformat(row["date"]),
                                Decimal(new), Decimal(old)))
        return tuple(divs), tuple(splits)


class FakeOpener:
    """A test opener that returns canned bytes per URL and records the calls."""

    def __init__(self, responses: dict[str, bytes]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, url: str) -> bytes:
        self.calls.append(url)
        if url not in self.responses:
            raise SourceError(f"no fake response for {url}")
        return self.responses[url]
