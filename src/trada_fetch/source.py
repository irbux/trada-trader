"""The source interface and adapters (design C.2).

One protocol ``Source`` with name, data_host, fetch_bars and fetch_events. Each
vendor is one adapter that sends requests to its one data host and to no other
host, on the initial request and on every redirect. It never calls a trading
endpoint. The client takes an injected opener, so tests use a fake. All adapters
write the same cache format.
"""

from __future__ import annotations

import json
import os
import urllib.request
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Callable, Protocol
from zoneinfo import ZoneInfo

import trada.data
from trada.data.bars import Bar
from trada.data.calendar import load_calendar
from trada.data.events import Dividend, Split

Opener = Callable[[str], bytes]

_CALENDAR = None


def _calendar():
    global _CALENDAR
    if _CALENDAR is None:
        _CALENDAR = load_calendar(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json")
    return _CALENDAR


def _api_token() -> str | None:
    """The paid-plan credential comes from the environment only, never from code (C.2).
    The owner's key file names it EODHD_API_TOKEN (E1)."""
    return os.environ.get("EODHD_API_TOKEN") or None


def _with_token(url: str) -> str:
    token = _api_token()
    return f"{url}&api_token={token}" if token else url


# The one fixed end-of-day endpoint base (C.2). EODHD_API_URL, when the owner sets it,
# must name exactly this base; the data host itself stays fixed in code (E1).
EODHD_EOD_BASE = "https://eodhd.com/api/eod"


def _check_api_url() -> None:
    """The data host stays fixed in code (one data host, C.2). EODHD_API_URL, when set,
    is accepted only as the end-of-day endpoint base (an optional trailing slash); any
    other value refuses the fetch. The error names the variable, never the key or the
    configured value (E1). Dividends and splits keep their own fixed paths on the host."""
    value = os.environ.get("EODHD_API_URL")
    if value is None or value in (EODHD_EOD_BASE, EODHD_EOD_BASE + "/"):
        return
    raise SourceError("EODHD_API_URL must be the fixed end-of-day endpoint https://eodhd.com/api/eod")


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
        try:
            return self._opener(url)
        except Exception:
            # Keep the credential and the full request URL out of error output (finding 12).
            raise SourceError(f"{self.name}: the data host request failed") from None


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
    volume = dec("volume")
    adj = dec("adjusted_close")
    if open_ is not None and close is not None:
        if high is None or low is None:
            raise SourceError(f"{day}: a regular bar needs high and low")
        if volume is None:
            raise SourceError(f"{day}: a regular bar needs a volume")
        return Bar(day, "regular", open_, high, low, close, volume, adj)
    if open_ is not None and close is None:
        raise SourceError(f"{day}: an eligible open with no close is a data error")
    # A missing volume is not an explicit zero: with no price it cannot be told apart
    # from a genuine no-trade session, so it is a data error, not a documented no_trade
    # (finding 12). An explicit "0" is a no_trade; a positive volume is no_eligible_price.
    if volume is None:
        raise SourceError(f"{day}: no eligible price and no volume; the session class is unknown")
    if volume > 0:
        return Bar(day, "no_eligible_price", None, None, None, None, volume, adj)
    return Bar(day, "no_trade", None, None, None, None, volume, adj)


def _parse_day(value) -> date | None:
    try:
        return date.fromisoformat(value)
    except (KeyError, TypeError, ValueError):
        return None


# The data hosts of each source adapter. A confirmation's independent source must not
# be the data vendor itself (ruling L-4). The guard reads these from the acceptance
# report so the trada package never imports trada_fetch.
ADAPTER_HOSTS: dict[str, tuple[str, ...]] = {"eodhd": ("eodhd.com",)}


def adapter_hosts(source_name: str) -> tuple[str, ...]:
    return ADAPTER_HOSTS.get(source_name, ())


def _training_dated(row, cutoff, *fields) -> bool:
    """True when any named dated field is a real date on or before the cutoff. An
    undatable training action is an error, never a later row (ruling L-2)."""
    for f in fields:
        d = _parse_day(row.get(f))
        if d is not None and d <= cutoff:
            return True
    return False


def _unsupported_cash(row) -> bool:
    """A non-cash or due-bill distribution is not supported by the cash data path (A.8,
    ruling L-2). The marker stops the snapshot before the row is reduced to cash fields."""
    kind = row.get("distribution_type")
    if kind is not None and str(kind).lower() not in ("cash", ""):
        return True
    due_bill = row.get("due_bill")
    return bool(due_bill) and str(due_bill).lower() not in ("false", "0", "")


class EodhdSource(_Adapter):
    """The EODHD adapter. Plan: EOD Historical Data: All World."""

    name = "eodhd"
    data_host = "eodhd.com"
    # The vendor identity comes from the adapter, not the registration (draft section 4):
    # a schema-8 registration names no vendor. The generation manifest records both.
    plan = "EOD Historical Data: All World"
    terms_version = "2026-12-08"

    def __init__(self, opener: Opener | None = None, *, retrieval_time: datetime | None = None,
                 cutoff: date | None = None) -> None:
        super().__init__(opener)
        # The retrieval time bounds which sessions have closed (review 11). An aware
        # datetime; tests inject one, production uses the current UTC time.
        self._retrieval_time = retrieval_time
        # Rows of sessions after the cutoff are kept raw and unread (item 11). The
        # adapter never parses, checks or prints their content; it only routes them.
        self.cutoff = cutoff or date(2011, 2, 1)
        self.later: dict[str, dict] = {}

    def _later_bucket(self, symbol: str) -> dict:
        return self.later.setdefault(symbol, {"bars": [], "dividends": [], "splits": []})

    def _closed(self, day: date, cal) -> bool:
        rt = self._retrieval_time or datetime.now(timezone.utc)
        if rt.tzinfo is None:
            rt = rt.replace(tzinfo=timezone.utc)
        close = datetime.combine(day, cal.close_time(day), tzinfo=ZoneInfo(cal.timezone))
        return close <= rt

    def fetch_bars(self, symbol: str, start: date, end: date) -> tuple[Bar, ...]:
        _check_api_url()
        url = _with_token(f"https://{self.data_host}/api/eod/{symbol}"
                          f"?from={start.isoformat()}&to={end.isoformat()}&fmt=json")
        rows = json.loads(self._get(url).decode("utf-8"))
        cal = _calendar()
        bars: list[Bar] = []
        for row in rows:
            try:
                day = date.fromisoformat(row["date"])
            except (KeyError, TypeError, ValueError):
                day = None
            # A later (or undatable) row is kept raw and unread; it never raises and
            # never enters a report (items 11, 15). A lost training date surfaces as a
            # missing bar in the coverage check, not as a silent pass.
            if day is None or day > self.cutoff:
                self._later_bucket(symbol)["bars"].append(row)
                continue
            # A returned date must lie in the requested range and be a closed exchange
            # session; the adapter does not store an out-of-range or non-session row
            # (finding 12).
            if not start <= day <= end:
                raise SourceError(f"{symbol}: a returned date is outside the requested range")
            if not cal.is_session_day(day):
                raise SourceError(f"{symbol}: a returned date is not an exchange session")
            if not self._closed(day, cal):
                raise SourceError(f"{symbol}: a returned session has not closed at retrieval time")
            # Check 2 on the delivered order, before the History sorts the rows (review
            # 10). A swapped or duplicate vendor date is a source ordering error.
            if bars and day <= bars[-1].day:
                raise SourceError(f"{symbol}: delivered bar dates must increase with no duplicate")
            bars.append(_classify_bar(row))
        return tuple(bars)

    def fetch_events(self, symbol: str, start: date, end: date):
        _check_api_url()
        url = _with_token(f"https://{self.data_host}/api/div/{symbol}"
                          f"?from={start.isoformat()}&to={end.isoformat()}&fmt=json")
        rows = json.loads(self._get(url).decode("utf-8"))
        cal = _calendar()
        divs: list[Dividend] = []
        for row in rows:
            ex = _parse_day(row.get("date"))
            if ex is not None and ex > self.cutoff:
                self._later_bucket(symbol)["dividends"].append(row)
                continue
            if ex is None:
                # An undatable action with a training-range dated field blocks acceptance;
                # it never moves to the later rows (ruling L-2). Later actions stay raw.
                if _training_dated(row, self.cutoff, "declarationDate", "announced_on",
                                   "recordDate", "paymentDate"):
                    raise SourceError(f"{symbol}: a training distribution has no ex-date")
                self._later_bucket(symbol)["dividends"].append(row)
                continue
            if _unsupported_cash(row):
                raise SourceError(f"{symbol}: a non-cash or due-bill distribution is not supported")
            if not start <= ex <= end:
                raise SourceError(f"{symbol}: a dividend date is outside the requested range")
            if not cal.is_session_day(ex):
                raise SourceError(f"{symbol}: a dividend ex-date is not an exchange session")
            announced = row.get("declarationDate") or row.get("announced_on")
            # The as-traded book uses the historical amount as paid on the ex-date
            # basis, not the vendor value restated for later splits (S3). EODHD
            # documents it in unadjustedValue and the payment currency in currency.
            # A settlement currency must be established before crediting dollar cash;
            # an absent currency is not assumed USD (SME 13).
            currency = row.get("currency")
            if currency != "USD":
                raise SourceError(f"{symbol}: dividend currency {currency!r} is not verified USD")
            amount = row.get("unadjustedValue")
            if amount is None:
                raise SourceError(f"{symbol}: dividend has no unadjustedValue (as-paid amount)")
            divs.append(Dividend(
                symbol, ex, Decimal(str(amount)),
                date.fromisoformat(row["paymentDate"]) if row.get("paymentDate") else None,
                date.fromisoformat(row["recordDate"]) if row.get("recordDate") else None,
                date.fromisoformat(announced) if announced else None,
                "date_only" if announced else None))
        surl = _with_token(f"https://{self.data_host}/api/splits/{symbol}"
                           f"?from={start.isoformat()}&to={end.isoformat()}&fmt=json")
        srows = json.loads(self._get(surl).decode("utf-8"))
        splits: list[Split] = []
        for row in srows:
            ex = _parse_day(row.get("date"))
            if ex is not None and ex > self.cutoff:
                self._later_bucket(symbol)["splits"].append(row)
                continue
            if ex is None:
                # The same dated-field rule as dividends (ruling L-2; review 9 / SME 8):
                # any training-range dated field makes an undatable split an error.
                if _training_dated(row, self.cutoff, "declarationDate", "announced_on",
                                   "recordDate", "paymentDate"):
                    raise SourceError(f"{symbol}: a training split has no ex-date")
                self._later_bucket(symbol)["splits"].append(row)
                continue
            if not start <= ex <= end:
                raise SourceError(f"{symbol}: a split date is outside the requested range")
            if not cal.is_session_day(ex):
                raise SourceError(f"{symbol}: a split ex-date is not an exchange session")
            new, old = str(row["split"]).split("/")
            # Collect the split announcement evidence the source gives (R-7). Without
            # a notice the event is unknown before its open and check 11 flags it.
            s_announced = row.get("declarationDate") or row.get("announced_on")
            splits.append(Split(symbol, ex, Decimal(new), Decimal(old),
                                date.fromisoformat(s_announced) if s_announced else None,
                                "date_only" if s_announced else None))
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
