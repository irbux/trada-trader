"""The source interface and adapters (design C.2).

One protocol ``Source`` with name, data_host, fetch_bars and fetch_events. Each
vendor is one adapter that sends requests to its one data host and to no other
host. It never calls a trading endpoint. The client takes an injected opener, so
tests use a fake. All adapters write the same cache format.
"""

from __future__ import annotations

import json
import urllib.request
from datetime import date
from decimal import Decimal
from typing import Callable, Protocol

from trada.data.bars import Bar, regular_bar
from trada.data.events import Dividend, Split

Opener = Callable[[str], bytes]


class Source(Protocol):
    name: str
    data_host: str

    def fetch_bars(self, symbol: str, start: date, end: date) -> tuple[Bar, ...]: ...

    def fetch_events(self, symbol: str, start: date, end: date) -> tuple[tuple[Dividend, ...], tuple[Split, ...]]: ...


class SourceError(ValueError):
    """A source request is not allowed or failed."""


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
        self._opener = opener or _https_opener

    def _get(self, url: str) -> bytes:
        host = url.split("://", 1)[-1].split("/", 1)[0]
        if host != self.data_host:
            raise SourceError(f"{self.name}: request to {host!r} is not its data host {self.data_host!r}")
        if not url.startswith("https://"):
            raise SourceError("only HTTPS is allowed")
        return self._opener(url)


class EodhdSource(_Adapter):
    """The EODHD adapter. Plan: EOD Historical Data: All World."""

    name = "eodhd"
    data_host = "eodhd.com"

    def fetch_bars(self, symbol: str, start: date, end: date) -> tuple[Bar, ...]:
        url = (f"https://{self.data_host}/api/eod/{symbol}"
               f"?from={start.isoformat()}&to={end.isoformat()}&fmt=json")
        rows = json.loads(self._get(url).decode("utf-8"))
        bars: list[Bar] = []
        for row in rows:
            day = date.fromisoformat(row["date"])
            bars.append(regular_bar(day, Decimal(str(row["open"])), Decimal(str(row["high"])),
                                    Decimal(str(row["low"])), Decimal(str(row["close"])),
                                    Decimal(str(row.get("volume", 0)))))
        return tuple(bars)

    def fetch_events(self, symbol: str, start: date, end: date):
        url = f"https://{self.data_host}/api/div/{symbol}?from={start.isoformat()}&to={end.isoformat()}&fmt=json"
        rows = json.loads(self._get(url).decode("utf-8"))
        divs: list[Dividend] = []
        for row in rows:
            divs.append(Dividend(symbol, date.fromisoformat(row["date"]),
                                 Decimal(str(row["value"])),
                                 date.fromisoformat(row["paymentDate"]) if row.get("paymentDate") else None))
        return tuple(divs), ()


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