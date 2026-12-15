"""The verified second-source input of check 12 (draft 1.5, "Verified Kibot input").

A Kibot daily file has 6 columns and no header: the date as MM/DD/YYYY, open, high, low,
close and volume. It names no symbol and no adjustment setting, so its receipt is the
only evidence for both. The reader reads each file and each receipt 1 time, hashes the
bytes and parses the same bytes. It has no network code. A file or receipt that is
missing, unreadable or fails a check is an input error: check 12 stops before it compares
a value (draft 1.4, item 8).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any, Mapping
from urllib.parse import parse_qs, urlsplit

from trada.canonical import sha256_hex

# The registered second source and its hosts (draft 3.2, section 4). A confirmation that
# clears a check-12 finding must not use one of these hosts or a subdomain.
SECOND_SOURCE_HOSTS: dict[str, tuple[str, ...]] = {"kibot_unadjusted_daily": ("kibot.com",)}
RECEIPT_KEYS = frozenset({"url", "retrieved_on", "sha256", "rows", "first", "last"})
# Query keys that carry login data. A receipt must hold none of them (draft 1.5).
_LOGIN_KEYS = frozenset({"user", "username", "login", "password", "pass", "pwd", "token",
                         "apikey", "api_key", "key", "secret", "session"})
_HEX64 = re.compile(r"[0-9a-f]{64}")


class SecondSourceError(ValueError):
    """The second-source input is missing, unreadable or not verified."""


@dataclass(frozen=True)
class SecondSourceInput:
    """The verified rows of all symbols and the input record of each for the report."""
    name: str
    rows: Mapping[str, Mapping[date, tuple[Decimal, Decimal]]]
    inputs: Mapping[str, dict[str, Any]]


def second_source_hosts(name: str) -> tuple[str, ...]:
    return SECOND_SOURCE_HOSTS.get(name, ())


def _inside(acceptance_dir: Path, relative: Any, where: str) -> Path:
    """A path below <research>/acceptance/; no absolute path and no '..' part."""
    if not isinstance(relative, str) or not relative:
        raise SecondSourceError(f"{where}: the path is missing")
    pure = PurePosixPath(relative)
    if pure.is_absolute() or ".." in pure.parts or "\\" in relative:
        raise SecondSourceError(f"{where}: the path must be below the acceptance folder")
    return acceptance_dir / Path(*pure.parts)


def _read(path: Path, where: str) -> bytes:
    try:
        return path.read_bytes()
    except OSError as exc:
        raise SecondSourceError(f"{where}: the file is missing or unreadable: {exc}") from exc


def _iso(text: Any, where: str) -> date:
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise SecondSourceError(f"{where} must be a canonical ISO date (YYYY-MM-DD)")
    try:
        return date.fromisoformat(text)
    except ValueError as exc:
        raise SecondSourceError(f"{where} is not a real date") from exc


def _check_receipt(receipt: dict, symbol: str, name: str, scope_start: date, scope_end: date) -> dict:
    where = f"second source {symbol} receipt"
    if not isinstance(receipt, dict) or set(receipt) != RECEIPT_KEYS:
        raise SecondSourceError(f"{where} must hold exactly the keys {sorted(RECEIPT_KEYS)}")
    url = receipt["url"]
    if not isinstance(url, str) or any(c.isspace() for c in url):
        raise SecondSourceError(f"{where}: url must be one URL")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not any(host == h or host.endswith("." + h)
                                          for h in second_source_hosts(name)):
        raise SecondSourceError(f"{where}: url must be an https request to the second source")
    if parts.username is not None or parts.password is not None:
        raise SecondSourceError(f"{where}: url must hold no login data")
    query = parse_qs(parts.query, keep_blank_values=True)
    if any(k.lower() in _LOGIN_KEYS for k in query):
        raise SecondSourceError(f"{where}: url must hold no login data")
    if any(len(v) != 1 for v in query.values()):
        raise SecondSourceError(f"{where}: url names a request key 2 times")
    q = {k: v[0] for k, v in query.items()}
    if q.get("action") != "history":
        raise SecondSourceError(f"{where}: url is not a history request")
    if q.get("symbol") != symbol:
        raise SecondSourceError(f"{where}: url requests the symbol {q.get('symbol')!r}, not {symbol!r}")
    if q.get("interval") != "daily":
        raise SecondSourceError(f"{where}: url requests the interval {q.get('interval')!r}, not daily")
    if q.get("unadjusted") != "1":
        raise SecondSourceError(f"{where}: url does not request unadjusted=1")
    start = _iso(q.get("startdate"), f"{where} startdate")
    end = _iso(q.get("enddate"), f"{where} enddate")
    if start > scope_start or end < scope_end:
        raise SecondSourceError(f"{where}: the requested range does not cover the vintage scope "
                                f"{scope_start.isoformat()} to {scope_end.isoformat()}")
    _iso(receipt["retrieved_on"], f"{where} retrieved_on")
    if not isinstance(receipt["sha256"], str) or not _HEX64.fullmatch(receipt["sha256"]):
        raise SecondSourceError(f"{where}: sha256 must be 64 lower-case hex digits")
    rows = receipt["rows"]
    if isinstance(rows, bool) or not isinstance(rows, int) or rows < 0:
        raise SecondSourceError(f"{where}: rows must be a count")
    return {"requested_symbol": symbol, "interval": "daily", "adjustment": "unadjusted=1",
            "requested_start": start.isoformat(), "requested_end": end.isoformat(),
            "retrieved_on": receipt["retrieved_on"], "rows": rows}


def _price(text: str, where: str) -> Decimal:
    try:
        value = Decimal(text.strip())
    except InvalidOperation as exc:
        raise SecondSourceError(f"{where}: {text!r} is not a number") from exc
    if not value.is_finite() or value <= 0:
        raise SecondSourceError(f"{where}: a price must be finite and positive")
    return value


def parse_daily_file(raw: bytes, symbol: str, *,
                     cutoff: date | None = None) -> dict[date, tuple[Decimal, Decimal]]:
    """Parse 1 Kibot daily file: 6 columns, ascending dates with no duplicate date, and
    finite positive prices. Return the open and the close of each session.

    With a ``cutoff`` (sealing), the date of each row is read before its other cells. A
    row after the cutoff stops the parse with 1 message that holds no value and no line
    number. A row with a date that cannot be read is after the cutoff when it follows the
    row of the cutoff session, because dates increase. Each row up to the cutoff must be
    plain ASCII; a byte that is not ASCII in a later row does not change the message."""
    # Bytes that are not ASCII become lone surrogates, so the date of each row is read
    # before its row is judged; such a row is refused below unless it is after the cutoff.
    text = raw.decode("ascii", errors="surrogateescape")
    rows: dict[date, tuple[Decimal, Decimal]] = {}
    previous: date | None = None
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        where = f"second source {symbol} line {number}"
        cells = line.split(",")
        m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{4})", cells[0].strip(), flags=re.ASCII)
        try:
            day = date(int(m.group(3)), int(m.group(1)), int(m.group(2))) if m else None
        except ValueError:
            day = None
        if cutoff is not None and (day > cutoff if day is not None else previous == cutoff):
            raise SecondSourceError(f"second source {symbol}: the file has a row after the cutoff "
                                    f"{cutoff.isoformat()}")
        if not line.isascii():
            raise SecondSourceError(f"second source {symbol}: the file is not plain text")
        if not m:
            raise SecondSourceError(f"{where}: the date must be MM/DD/YYYY")
        if day is None:
            raise SecondSourceError(f"{where}: the date is not real")
        if len(cells) != 6:
            raise SecondSourceError(f"{where}: a row must have 6 columns")
        if previous is not None and day <= previous:
            raise SecondSourceError(f"{where}: dates must increase with no duplicate date")
        previous = day
        open_, high, low, close = (_price(c, where) for c in cells[1:5])
        try:
            volume = Decimal(cells[5].strip())
        except InvalidOperation as exc:
            raise SecondSourceError(f"{where}: the volume is not a number") from exc
        if not volume.is_finite() or volume < 0:
            raise SecondSourceError(f"{where}: the volume must be finite and not negative")
        rows[day] = (open_, close)
    return rows


def load_second_source(spec: Any, acceptance_dir: str | Path, *, registered_name: str,
                       symbols: tuple[str, ...], scope_starts: Mapping[str, date],
                       scope_end: date, cutoff: date | None) -> SecondSourceInput:
    """Read and verify 1 file and 1 receipt for each required symbol (draft 1.5).

    ``spec`` is the ``second_source`` part of the field evidence. Its ``name`` must equal
    the registered second source. Each required symbol has exactly 1 file and 1 receipt
    below the acceptance folder. The receipt names the symbol, the daily interval, the
    setting ``unadjusted=1`` and a range that covers the vintage scope. The file and the
    receipt SHA-256 must equal the evidence; the file SHA-256 must equal the receipt; the
    rows, first and last date must equal the parsed rows. 2 symbols with the same file
    digest are refused. For a train-1 vintage (``cutoff``), a row after the cutoff is
    refused before any value is compared (sealing)."""
    acceptance_dir = Path(acceptance_dir)
    if not isinstance(spec, dict):
        raise SecondSourceError("the field evidence has no second_source part")
    if set(spec) != {"name", "files"}:
        raise SecondSourceError("second_source must hold exactly the keys name and files")
    if spec["name"] != registered_name:
        raise SecondSourceError(f"second_source.name {spec['name']!r} is not the registered "
                                f"second source {registered_name!r}")
    files = spec["files"]
    if not isinstance(files, dict) or set(files) != set(symbols):
        raise SecondSourceError("second_source.files must name exactly the required symbols")
    rows_by_symbol: dict[str, dict[date, tuple[Decimal, Decimal]]] = {}
    inputs: dict[str, dict[str, Any]] = {}
    seen_digests: dict[str, str] = {}
    for symbol in sorted(symbols):
        entry = files[symbol]
        where = f"second source {symbol}"
        if not isinstance(entry, dict) or set(entry) != {"copy", "sha256", "receipt", "receipt_sha256"}:
            raise SecondSourceError(f"{where}: the entry must hold copy, sha256, receipt and receipt_sha256")
        receipt_raw = _read(_inside(acceptance_dir, entry["receipt"], f"{where} receipt"), f"{where} receipt")
        if sha256_hex(receipt_raw) != entry["receipt_sha256"]:
            raise SecondSourceError(f"{where}: the receipt digest differs from the field evidence")
        try:
            receipt = json.loads(receipt_raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise SecondSourceError(f"{where}: the receipt is not JSON") from exc
        record = _check_receipt(receipt, symbol, registered_name,
                                scope_starts.get(symbol, min(scope_starts.values())), scope_end)
        raw = _read(_inside(acceptance_dir, entry["copy"], where), where)
        digest = sha256_hex(raw)
        if digest != entry["sha256"] or digest != receipt["sha256"]:
            raise SecondSourceError(f"{where}: the file digest differs from the receipt or the field evidence")
        if digest in seen_digests:
            raise SecondSourceError(f"{where}: the file has the same digest as {seen_digests[digest]}")
        seen_digests[digest] = symbol
        rows = parse_daily_file(raw, symbol, cutoff=cutoff)
        days = sorted(rows)
        if (receipt["rows"] != len(days) or not days or receipt["first"] != days[0].isoformat()
                or receipt["last"] != days[-1].isoformat()):
            raise SecondSourceError(f"{where}: rows, first and last of the receipt differ from the file")
        rows_by_symbol[symbol] = rows
        inputs[symbol] = {"file_sha256": digest, "receipt_sha256": entry["receipt_sha256"], **record}
    return SecondSourceInput(registered_name, rows_by_symbol, inputs)
