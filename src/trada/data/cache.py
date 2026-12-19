"""Generations, manifest, digests and a pinned read-only reader (design C.2).

One generation is one unit: all bars, all events and the manifest are written
into a new folder, then ``CURRENT`` is replaced with one atomic rename. A reader
reads ``CURRENT`` one time and then reads only that folder. Only the fetcher
writes; readers open the cache read-only.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from typing import Any, Literal, Mapping

from trada.canonical import decimal_str, hash_canonical, sha256_hex
from trada.data.bars import Bar
from trada.data.events import Dividend, Split, Termination

CACHE_SCHEMA = "trada/price-cache/1"
BAR_COLUMNS = ("date", "bar_class", "open", "high", "low", "close", "volume", "vendor_adj_close")
EVENT_COLUMNS = ("kind", "ex_date", "pay_date", "record_date", "amount",
                 "split_new", "split_old", "announced_on", "announcement_evidence_kind",
                 "announcement_time", "cash_in_lieu", "cash_in_lieu_pay_date", "cash_in_lieu_amount",
                 "cash_in_lieu_announced_on", "cash_in_lieu_evidence_kind",
                 "cash_in_lieu_announcement_time")
# The original v1 event header (nine columns). A generation written by the old
# writer still reads: the added fields default to empty (finding 16).
LEGACY_EVENT_COLUMNS = ("kind", "ex_date", "pay_date", "record_date", "amount",
                        "split_new", "split_old", "announced_on", "announcement_evidence_kind")
# The intermediate v1 event header (thirteen columns), written before the settlement
# notice fields existed. Missing settlement evidence reads as unknown (R16).
INTERMEDIATE_EVENT_COLUMNS = ("kind", "ex_date", "pay_date", "record_date", "amount",
                              "split_new", "split_old", "announced_on", "announcement_evidence_kind",
                              "announcement_time", "cash_in_lieu", "cash_in_lieu_pay_date",
                              "cash_in_lieu_amount")
EVENT_HEADER_FORMS = (EVENT_COLUMNS, INTERMEDIATE_EVENT_COLUMNS, LEGACY_EVENT_COLUMNS)


class CacheError(ValueError):
    """The cache generation is missing, corrupt or has an unknown schema."""


class CacheRowFormatError(CacheError):
    """A training row has an invalid date or price."""


class CacheDateFormatError(CacheRowFormatError):
    """A training row lacks a usable session or ex-date."""


class BarPriceFormatError(CacheRowFormatError):
    """A non-empty bar price is outside the Price form."""


def parse_price(text: str) -> Decimal:
    """Keep the delivered scale within the 28 digits used by the quality checks."""
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,18})?", text):
        raise ValueError("invalid price form")
    if not text.strip("0."):
        raise ValueError("expected a positive price")
    return Decimal(text)


def _d(value: Decimal | None) -> str:
    return "" if value is None else decimal_str(value)


def _s(value: date | None) -> str:
    return "" if value is None else value.isoformat()


def _parse_d(text: str) -> Decimal | None:
    return None if text == "" else Decimal(text)


def _parse_s(text: str) -> date | None:
    return None if text == "" else date.fromisoformat(text)


def _t(value: time | None) -> str:
    return "" if value is None else value.isoformat()


def _parse_t(text: str) -> time | None:
    return None if text == "" else time.fromisoformat(text)


def _b(value: bool) -> str:
    return "true" if value else ""


def bar_to_row(bar: Bar) -> dict[str, str]:
    return {"date": bar.day.isoformat(), "bar_class": bar.bar_class,
            "open": _d(bar.open), "high": _d(bar.high), "low": _d(bar.low),
            "close": _d(bar.close), "volume": _d(bar.volume),
            "vendor_adj_close": _d(bar.vendor_adj_close)}


def row_to_bar(row: Mapping[str, str], *, symbol: str = "") -> Bar:
    day = date.fromisoformat(row["date"])

    def price(field: str) -> Decimal | None:
        text = row[field]
        if text == "":
            return None
        try:
            return parse_price(text)
        except ValueError as exc:
            session = f"{symbol} {day}" if symbol else str(day)
            raise BarPriceFormatError(f"invalid delivered price for {session} {field}") from exc

    return Bar(
        day,
        row["bar_class"],
        price("open"),
        price("high"),
        price("low"),
        price("close"),
        _parse_d(row["volume"]),
        price("vendor_adj_close"),
    )


def events_to_rows(dividends: tuple[Dividend, ...], splits: tuple[Split, ...],
                   terminations: tuple[Termination, ...]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for div in dividends:
        rows.append({"kind": "dividend", "ex_date": _s(div.ex_date), "pay_date": _s(div.pay_date),
                     "record_date": _s(div.record_date), "amount": _d(div.amount),
                     "split_new": "", "split_old": "", "announced_on": _s(div.announced_on),
                     "announcement_evidence_kind": div.evidence_kind or "",
                     "announcement_time": _t(div.announced_at),
                     "cash_in_lieu": "", "cash_in_lieu_pay_date": "", "cash_in_lieu_amount": "",
                     "cash_in_lieu_announced_on": "", "cash_in_lieu_evidence_kind": "",
                     "cash_in_lieu_announcement_time": ""})
    for split in splits:
        rows.append({"kind": "split", "ex_date": _s(split.ex_date), "pay_date": "", "record_date": "",
                     "amount": "", "split_new": _d(split.new), "split_old": _d(split.old),
                     "announced_on": _s(split.announced_on),
                     "announcement_evidence_kind": split.evidence_kind or "",
                     "announcement_time": _t(split.announced_at),
                     "cash_in_lieu": _b(split.cash_in_lieu),
                     "cash_in_lieu_pay_date": _s(split.cash_in_lieu_pay_date),
                     "cash_in_lieu_amount": _d(split.cash_in_lieu_amount),
                     "cash_in_lieu_announced_on": _s(split.cash_in_lieu_announced_on),
                     "cash_in_lieu_evidence_kind": split.cash_in_lieu_evidence_kind or "",
                     "cash_in_lieu_announcement_time": _t(split.cash_in_lieu_announced_at)})
    for term in terminations:
        rows.append({"kind": "termination", "ex_date": _s(term.day), "pay_date": "", "record_date": "",
                     "amount": _d(term.proceeds), "split_new": "", "split_old": "",
                     "announced_on": "", "announcement_evidence_kind": "",
                     "announcement_time": "", "cash_in_lieu": "",
                     "cash_in_lieu_pay_date": "", "cash_in_lieu_amount": "",
                     "cash_in_lieu_announced_on": "", "cash_in_lieu_evidence_kind": "",
                     "cash_in_lieu_announcement_time": ""})
    return rows


def rows_to_events(symbol: str, rows: list[dict[str, str]]) -> tuple[
        tuple[Dividend, ...], tuple[Split, ...], tuple[Termination, ...]]:
    divs: list[Dividend] = []
    spl: list[Split] = []
    terms: list[Termination] = []
    for row in rows:
        kind = row["kind"]
        announced = _parse_s(row["announced_on"])
        evidence = row["announcement_evidence_kind"] or None
        announced_at = _parse_t(row.get("announcement_time", ""))
        if kind == "dividend":
            divs.append(Dividend(symbol, _parse_s(row["ex_date"]), _parse_d(row["amount"]),
                                 _parse_s(row["pay_date"]), _parse_s(row["record_date"]),
                                 announced, evidence, announced_at))
        elif kind == "split":
            spl.append(Split(symbol, _parse_s(row["ex_date"]), _parse_d(row["split_new"]),
                             _parse_d(row["split_old"]), announced, evidence, announced_at,
                             cash_in_lieu=row.get("cash_in_lieu", "") == "true",
                             cash_in_lieu_pay_date=_parse_s(row.get("cash_in_lieu_pay_date", "")),
                             cash_in_lieu_amount=_parse_d(row.get("cash_in_lieu_amount", "")),
                             cash_in_lieu_announced_on=_parse_s(row.get("cash_in_lieu_announced_on", "")),
                             cash_in_lieu_evidence_kind=row.get("cash_in_lieu_evidence_kind", "") or None,
                             cash_in_lieu_announced_at=_parse_t(row.get("cash_in_lieu_announcement_time", ""))))
        elif kind == "termination":
            terms.append(Termination(symbol, _parse_s(row["ex_date"]), _parse_d(row["amount"])))
        else:
            raise CacheError(f"unknown event kind {kind!r}")
    return tuple(divs), tuple(spl), tuple(terms)


def _csv_bytes(columns: tuple[str, ...], rows: list[dict[str, str]]) -> bytes:
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=columns, lineterminator="\n")
    writer.writeheader()
    for row in rows:
        writer.writerow({c: row.get(c, "") for c in columns})
    return buf.getvalue().encode("utf-8")


def _parse_csv_bytes(raw: bytes, columns: tuple[str, ...], where: str) -> list[dict[str, str]]:
    """Parse CSV rows from the exact bytes that were hashed (one read, R-8)."""
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8"), newline=""))
    if tuple(reader.fieldnames or ()) != columns:
        raise CacheError(f"{where}: wrong columns")
    return [dict(row) for row in reader]


def _read_csv(path: Path, columns: tuple[str, ...]) -> list[dict[str, str]]:
    return _parse_csv_bytes(path.read_bytes(), columns, path.name)


def _event_columns_for(path: Path) -> tuple[str, ...]:
    """Accept the current, intermediate (13-column) or original nine-column v1 event
    header (finding 16, R16). The matching form drives the content digest."""
    return _event_columns_for_bytes(path.read_bytes(), path.name)


def _event_columns_for_bytes(raw: bytes, where: str) -> tuple[str, ...]:
    header = tuple(csv.DictReader(io.StringIO(raw.decode("utf-8"), newline="")).fieldnames or ())
    for form in EVENT_HEADER_FORMS:
        if header == form:
            return form
    raise CacheError(f"{where}: wrong columns")


def bar_content_digest(rows: list[dict[str, str]]) -> str:
    """Covers date, bar class and as-traded OHLC. Leaves out volume and vendor_adj_close."""
    covered = [{"date": r["date"], "bar_class": r["bar_class"], "open": r["open"],
                "high": r["high"], "low": r["low"], "close": r["close"]} for r in rows]
    return hash_canonical(covered)


def event_content_digest(rows: list[dict[str, str]], columns: tuple[str, ...] = EVENT_COLUMNS) -> str:
    covered = [{k: r.get(k, "") for k in columns} for r in rows]
    return hash_canonical(covered)


def event_record_identity(symbol: str, row: dict[str, str],
                          columns: tuple[str, ...] = EVENT_COLUMNS) -> str:
    """The identity of one event record includes its symbol (R-4): a correction binds
    to one fund's row, not to identical rows of other funds."""
    return hash_canonical({"symbol": symbol, "row": {k: row.get(k, "") for k in columns}})


def _file_entry(symbol: str, kind: str, rows: list[dict[str, str]], raw: bytes,
                columns: tuple[str, ...]) -> dict[str, Any]:
    dates = [r.get("date") or r.get("ex_date") for r in rows]
    dates = [d for d in dates if d]
    content = bar_content_digest(rows) if kind == "bars" else event_content_digest(rows)
    return {"symbol": symbol, "kind": kind,
            "first_date": min(dates) if dates else None,
            "last_date": max(dates) if dates else None,
            "row_count": len(rows), "sha256": sha256_hex(raw), "content_digest": content}


def generation_digest(manifest: Mapping[str, Any]) -> str:
    body = {k: v for k, v in manifest.items() if k != "generation_digest"}
    return hash_canonical(body)


@dataclass(frozen=True)
class GenerationMeta:
    source: str
    plan: str
    terms_version: str
    retrieval_time: str
    cutoff_session: str
    calendar_name: str
    calendar_version: int
    calendar_sha256: str


def write_generation(cache_dir: str | Path, generation_id: str, meta: GenerationMeta, *,
                     bars: Mapping[str, tuple[Bar, ...]],
                     dividends: Mapping[str, tuple[Dividend, ...]] | None = None,
                     splits: Mapping[str, tuple[Split, ...]] | None = None,
                     terminations: Mapping[str, Termination] | None = None,
                     later: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Write one generation and switch CURRENT with one atomic rename. Returns the manifest.

    A reused generation id is refused. The files are written into a unique staging
    folder and renamed into place as one unit, so a reader never sees a partial
    generation and an existing pinned generation is never modified (R22, T44).
    """
    import uuid
    base = Path(cache_dir) / "v1" / meta.source
    generations = base / "generations"
    gen = generations / generation_id
    if gen.exists():
        raise CacheError(f"generation {generation_id!r} already exists; a reused id is refused")
    generations.mkdir(parents=True, exist_ok=True)
    staging = generations / f".staging-{uuid.uuid4().hex}"
    (staging / "bars").mkdir(parents=True)
    (staging / "events").mkdir(parents=True)
    files: list[dict[str, Any]] = []
    try:
        for symbol in sorted(bars):
            rows = [bar_to_row(b) for b in bars[symbol]]
            raw = _csv_bytes(BAR_COLUMNS, rows)
            (staging / "bars" / f"{symbol}.csv").write_bytes(raw)
            files.append(_file_entry(symbol, "bars", rows, raw, BAR_COLUMNS))
        symbols = sorted(set(bars) | set(dividends or {}) | set(splits or {}) | set(terminations or {}))
        for symbol in symbols:
            rows = events_to_rows((dividends or {}).get(symbol, ()), (splits or {}).get(symbol, ()),
                                  ((terminations[symbol],) if symbol in (terminations or {}) else ()))
            raw = _csv_bytes(EVENT_COLUMNS, rows)
            (staging / "events" / f"{symbol}.csv").write_bytes(raw)
            files.append(_file_entry(symbol, "events", rows, raw, EVENT_COLUMNS))
        # Later-session rows are kept raw and unread (item 11). Store the vendor bytes
        # as delivered; no price, event or diagnostic is parsed from them.
        later_files: list[dict[str, Any]] = []
        if later:
            (staging / "later").mkdir(parents=True)
            for symbol in sorted(later):
                raw = json.dumps(later[symbol], sort_keys=True).encode("utf-8")
                (staging / "later" / f"{symbol}.json").write_bytes(raw)
                later_files.append({"symbol": symbol, "sha256": sha256_hex(raw)})
        manifest: dict[str, Any] = {
            "schema": CACHE_SCHEMA, "source": meta.source, "plan": meta.plan,
            "terms_version": meta.terms_version, "retrieval_time": meta.retrieval_time,
            "cutoff_session": meta.cutoff_session, "calendar_name": meta.calendar_name,
            "calendar_version": meta.calendar_version, "calendar_sha256": meta.calendar_sha256,
            "generation_id": generation_id, "files": files, "later_files": later_files,
        }
        manifest["generation_digest"] = generation_digest(manifest)
        (staging / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=1), encoding="utf-8")
        # Publish the whole unit with one atomic rename; refuse a reused id again.
        if gen.exists():
            raise CacheError(f"generation {generation_id!r} already exists; a reused id is refused")
        os.rename(staging, gen)
    except BaseException:
        if staging.exists():
            import shutil
            shutil.rmtree(staging, ignore_errors=True)
        raise
    _switch_current(base, generation_id)
    return manifest


def _switch_current(base: Path, generation_id: str) -> None:
    """Serialize the pointer switch; two writers never share one temporary file."""
    import fcntl
    import uuid
    base.mkdir(parents=True, exist_ok=True)
    lock_path = base / ".current.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        tmp = base / f".CURRENT.{uuid.uuid4().hex}.tmp"
        tmp.write_text(generation_id, encoding="utf-8")
        os.replace(tmp, base / "CURRENT")
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read_current(cache_dir: str | Path, source: str) -> str:
    path = Path(cache_dir) / "v1" / source / "CURRENT"
    if not path.exists():
        raise CacheError(f"no current generation for source {source!r}")
    return path.read_text(encoding="utf-8").strip()


def _classify_row_date(
    raw: str, cutoff_date: date
) -> Literal["train", "later", "malformed_train", "undatable"]:
    """Use a recoverable date only to seal later rows, never to repair training data."""
    try:
        day = date.fromisoformat(raw)
    except ValueError:
        stripped = raw.strip()
    else:
        return "train" if day <= cutoff_date else "later"

    if not stripped:
        return "undatable"
    try:
        day = date.fromisoformat(stripped)
    except ValueError:
        try:
            day = datetime.fromisoformat(stripped).date()
        except ValueError:
            return _classify_date_prefix(stripped, cutoff_date)
    return "later" if day > cutoff_date else "malformed_train"


def _classify_date_prefix(
    text: str, cutoff_date: date
) -> Literal["later", "malformed_train", "undatable"]:
    """An impossible calendar date can still identify a row beyond the cutoff."""
    prefix = re.match(r"^([0-9]{4})[-/]([0-9]{2})[-/]([0-9]{2})(?:$|[^0-9])", text)
    if not prefix:
        prefix = re.match(r"^([0-9]{4})([0-9]{2})([0-9]{2})(?:$|[^0-9])", text)
    if not prefix:
        return "undatable"
    parts = tuple(map(int, prefix.groups()))
    cutoff = (cutoff_date.year, cutoff_date.month, cutoff_date.day)
    return "later" if parts > cutoff else "malformed_train"


_EVENT_DATES = (
    "pay_date",
    "record_date",
    "announced_on",
    "cash_in_lieu_pay_date",
    "cash_in_lieu_announced_on",
)


def _training_rows(
    rows: list[dict[str, str]], symbol: str, kind: str, cutoff_date: date | None
) -> list[dict[str, str]]:
    date_key = "date" if kind == "bars" else "ex_date"
    if cutoff_date is None:
        return [row for row in rows if row.get(date_key)]

    train = []
    for row in rows:
        status = _classify_row_date(row.get(date_key) or "", cutoff_date)
        if status == "train":
            train.append(row)
        elif status == "later":
            continue
        elif kind == "bars":
            if status == "malformed_train":
                raise CacheDateFormatError(f"invalid training bar date for {symbol}")
        elif status == "malformed_train" or any(
            row.get(key)
            and _classify_row_date(row[key], cutoff_date)
            in ("train", "malformed_train")
            for key in _EVENT_DATES
        ):
            raise CacheDateFormatError(f"invalid training event date for {symbol}")
    return train


class PinnedReader:
    """Reads one pinned generation, read-only. It verifies every file digest."""

    def __init__(self, cache_dir: str | Path, source: str, generation_id: str | None = None) -> None:
        self.base = Path(cache_dir) / "v1" / source
        self.generation_id = generation_id if generation_id is not None else read_current(cache_dir, source)
        self.gen = self.base / "generations" / self.generation_id
        manifest_path = self.gen / "manifest.json"
        if not manifest_path.exists():
            raise CacheError(f"generation {self.generation_id!r} has no manifest")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("schema") != CACHE_SCHEMA:
            raise CacheError(f"unknown cache schema {manifest.get('schema')!r}")
        if generation_digest(manifest) != manifest.get("generation_digest"):
            raise CacheError("the generation digest does not match the manifest")
        self.manifest = manifest
        self._bars: dict[str, tuple[Bar, ...]] = {}
        self._events: dict[str, tuple[tuple[Dividend, ...], tuple[Split, ...], tuple[Termination, ...]]] = {}
        cutoff = manifest.get("cutoff_session")
        try:
            cutoff_date = date.fromisoformat(cutoff) if cutoff is not None else None
        except (TypeError, ValueError) as exc:
            raise CacheError("invalid cutoff session") from exc
        for entry in manifest["files"]:
            symbol, kind = entry["symbol"], entry["kind"]
            path = self.gen / kind / f"{symbol}.csv"
            raw = path.read_bytes()
            if sha256_hex(raw) != entry["sha256"]:
                raise CacheError(f"{symbol} {kind}: file digest does not match")
            # Parse the exact bytes just hashed; the file is not opened again (R-8).
            if kind == "bars":
                rows = _parse_csv_bytes(raw, BAR_COLUMNS, f"{symbol} bars")
                content = bar_content_digest(rows)
            else:
                columns = _event_columns_for_bytes(raw, f"{symbol} events")
                rows = _parse_csv_bytes(raw, columns, f"{symbol} events")
                content = event_content_digest(rows, columns)
            if content != entry["content_digest"]:
                raise CacheError(f"{symbol} {kind}: content digest does not match")
            # Convert only the training partition (ruling L-7). In an older-format file
            # that mixes rows, later rows stay unread and unconverted; their content
            # (malformed or not) never reaches a quality check or an output.
            train = _training_rows(rows, symbol, kind, cutoff_date)
            if kind == "bars":
                self._bars[symbol] = tuple(row_to_bar(r, symbol=symbol) for r in train)
            else:
                self._events[symbol] = rows_to_events(symbol, train)
        # The training reader never opens or hashes the later files (ruling L-7). They
        # stay in the cache raw and unread; their content cannot change acceptance or
        # any training output. The manifest records their digests for the fetcher only.

    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted(self._bars))

    def bars(self, symbol: str) -> tuple[Bar, ...]:
        return self._bars.get(symbol, ())

    def events(self, symbol: str) -> tuple[tuple[Dividend, ...], tuple[Split, ...], tuple[Termination, ...]]:
        return self._events.get(symbol, ((), (), ()))