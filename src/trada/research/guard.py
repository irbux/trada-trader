"""The one real-data guard (design C.8, A.11, addendum items 2, 3, 5).

Only this function authorizes a real-data run and opens a research snapshot. It checks
the registration, evidence and initial resolutions hashes against the approval file,
the running build and effective settings against the newest build authorization, the
registered sizing/limits and fold dates, the window ``train-1`` and the pair (1, 0),
the newest committed vintage entry against the snapshot, its report and the ledger
``vintage_accepted`` record, and the ledger chain. It reads each snapshot file one time
and builds the History from those exact bytes; the runner never opens a snapshot.

The addendum removes the read-only mount, the git HEAD/blob/history proofs, the fixed
checkout path and the approval-commit forensics. The threat model is mistakes (wrong
data, code or window) and peeking, not a person with write access on our own host.
If any condition is false, the command exits with code 64 and prints no result.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, replace
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from datetime import date
from decimal import Decimal
from pathlib import Path
from types import MappingProxyType
from typing import Any, NewType, TypeGuard

from trada.canonical import hash_canonical, sha256_hex
from trada.config import Limits, SizingConfig
from trada.data.bars import Bar, History
from trada.data.cache import (BAR_COLUMNS, EVENT_COLUMNS, BarPriceFormatError, bar_content_digest, bar_to_row,
                              event_content_digest, generation_digest, _parse_csv_bytes,
                              row_to_bar, rows_to_events)
from trada.data.calendar import ExchangeCalendar
from trada.data.quality import QualityIssue, Resolution, parse_report_price
from trada.prereg import (Approval, Prereg, PreregError, Vintage, RegistrationPaths, check_fold_dates,
                          check_limits_and_sizing, check_lineage, check_registration_names,
                          load_approval, load_build, load_registration, load_resolutions,
                          load_vintages, registration_paths)


class GuardError(ValueError):
    """A real-data run is not authorized."""


# The first training window and its warm-up end here (A.11). A train-1 snapshot is
# physically bounded to sessions up to and including this date.
TRAIN_CUTOFF = date(2011, 2, 1)


@dataclass(frozen=True)
class GuardResult:
    ok: bool
    errors: tuple[str, ...]
    vintage: Any = None
    snapshot_dir: Path | None = None
    registration: Prereg | None = None
    files: tuple[dict, ...] = ()
    acceptance_report_digest: str | None = None
    resolutions_sha256: str | None = None
    evidence_sha256: str | None = None
    vintages_sha256: str | None = None
    initial_state_digest: str | None = None
    history: Any = None
    resolutions: tuple = ()
    approval: Any = None
    build: Any = None


def source_tree_digest(package_dir: str | Path) -> str:
    """The digest of the running source tree, including the data adapter (S3)."""
    base = Path(package_dir)
    entries = []
    for path in sorted(base.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        entries.append({"path": str(path.relative_to(base)), "sha256": sha256_hex(path.read_bytes())})
    fetch_dir = base.parent / "trada_fetch"
    if fetch_dir.is_dir():
        for path in sorted(fetch_dir.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            entries.append({"path": "trada_fetch/" + str(path.relative_to(fetch_dir)),
                            "sha256": sha256_hex(path.read_bytes())})
    return hash_canonical(entries)


def settings_digest(prereg: Prereg, limits: Limits | None = None,
                    sizing_config: SizingConfig | None = None) -> str:
    """The digest of the effective execution settings the engine uses (A.10, S4)."""
    raw = prereg.raw
    limits_section: dict[str, Any] = dict(raw["limits"])
    if limits is not None:
        for key in limits_section:
            if hasattr(limits, key):
                value = getattr(limits, key)
                limits_section[key] = str(value) if not isinstance(value, (tuple, list, int)) else value
    sizing_section: dict[str, Any] = dict(raw["sizing"])
    if sizing_config is not None:
        for key in ("headroom", "rebalance_band", "min_order_notional_usd", "share_mode", "quantity_step"):
            value = getattr(sizing_config, key)
            sizing_section[key] = str(value) if not isinstance(value, str) else value
    return hash_canonical({"limits": limits_section, "sizing": sizing_section,
                           "costs": raw["costs"], "fees": raw["fees"], "account": raw["account"],
                           "schedule": raw["schedule"], "execution": raw["execution"]})


def _requested_registration_errors(requested_path: str | Path | None, prereg: Prereg) -> list[str]:
    """The caller's --prereg must resolve to the exact approved bytes (B1, review 1 /
    SME 2). The variant list, trial count and sizing come only from the registration
    this guard verifies, never from a sibling file."""
    if requested_path is None:
        return []
    try:
        if sha256_hex(Path(requested_path).read_bytes()) != prereg.sha256:
            return ["the requested registration differs from the approved registration"]
    except OSError as exc:
        return [f"the requested registration is missing or unreadable: {exc}"]
    return []


def _approved_inputs_errors(paths: RegistrationPaths, prereg: Prereg, approval: Approval) -> list[str]:
    """The registration, evidence and initial resolutions hashes equal the approval
    file (item 2). The resolutions file may grow by valid confirmations, so only its
    initial content is fixed. The approval and the resolutions file must name this
    registration (draft 3.1), and the lineage must hold in the folder (A.5)."""
    errors: list[str] = []
    try:
        if prereg.sha256 != approval.registration_sha256:
            errors.append("the registration differs from the approved hash")
        evidence_sha = sha256_hex(paths.evidence.read_bytes())
        if evidence_sha != approval.evidence_sha256:
            errors.append("the evidence file differs from the approved hash")
        resolutions = load_resolutions(paths.resolutions, registration_schema=prereg.schema)
        if sha256_hex(resolutions.initial_bytes) != approval.resolutions_initial_sha256:
            errors.append("the initial resolutions differ from the approved hash")
        check_registration_names(prereg, approval=approval, resolutions=resolutions)
    except (OSError, PreregError) as exc:
        errors.append(f"an approved input is missing or invalid: {exc}")
    try:
        check_lineage(prereg, paths.registration.parent)
    except (OSError, PreregError) as exc:
        errors.append(f"the lineage check failed: {exc}")
    return errors


def _build_errors(prereg: Prereg, paths: RegistrationPaths, package_dir: Path,
                  limits: Limits | None, sizing_config: SizingConfig | None) -> tuple[list[str], Any]:
    """The running source tree and effective settings equal the newest build entry
    (item 3, condition 3). A later reviewed build does not invalidate an unchanged
    vintage; each entry stands on its own digest (review 12)."""
    errors: list[str] = []
    build = None
    try:
        build = load_build(paths.build)
        check_registration_names(prereg, build=build)
        if source_tree_digest(package_dir) != build.source_tree_digest:
            errors.append("the running source tree differs from the reviewed build")
        if limits is not None and sizing_config is not None:
            if settings_digest(prereg, limits, sizing_config) != build.settings_digest:
                errors.append("the effective settings differ from the reviewed build")
    except (PreregError, FileNotFoundError, OSError) as exc:
        errors.append(f"the build authorization is missing or invalid: {exc}")
    return errors, build


def _verify_snapshot(snapshot_dir: Path, vintage: Any, calendar: ExchangeCalendar
                     ) -> tuple[list[dict], str, History, dict]:
    """Recompute the manifest, calendar, file set and every file digest. Read each file
    one time and parse the exact bytes that were hashed (item 5, R-8)."""
    manifest = json.loads((snapshot_dir / "manifest.json").read_text("utf-8"))
    if generation_digest(manifest) != manifest.get("generation_digest"):
        raise GuardError("the snapshot generation digest does not match the manifest")
    calendar_hash = sha256_hex((snapshot_dir / "calendar.json").read_bytes())
    if calendar_hash != vintage.calendar_hash or calendar_hash != calendar.sha256:
        raise GuardError("the snapshot calendar hash differs from the vintage")
    listed = {(e["symbol"], e["kind"]) for e in manifest["files"]}
    present = set()
    for kind in ("bars", "events"):
        for path in (snapshot_dir / kind).glob("*.csv"):
            present.add((path.stem, kind))
    if present != listed:
        raise GuardError("the snapshot file set differs from the manifest")
    if manifest.get("scope") != vintage.scope:
        raise GuardError("the snapshot scope differs from the vintage entry")
    cutoff = manifest.get("cutoff_session")
    if vintage.scope == "train-1" and cutoff != TRAIN_CUTOFF.isoformat():
        raise GuardError("the train-1 snapshot cutoff is not 2011-02-01")
    for key, expected in (("source", vintage.source), ("plan", vintage.plan),
                          ("schema", vintage.schema), ("retrieval_time", vintage.retrieval_time)):
        if manifest.get(key) != expected:
            raise GuardError(f"the snapshot {key} differs from the vintage entry")
    bars: dict[str, tuple] = {}
    dividends: dict[str, tuple] = {}
    splits: dict[str, tuple] = {}
    terminations: dict[str, Any] = {}
    for entry in manifest["files"]:
        symbol, kind = entry["symbol"], entry["kind"]
        raw = (snapshot_dir / kind / f"{symbol}.csv").read_bytes()
        if sha256_hex(raw) != entry["sha256"]:
            raise GuardError(f"{symbol} {kind}: file digest does not match the manifest")
        columns = BAR_COLUMNS if kind == "bars" else EVENT_COLUMNS
        rows = _parse_csv_bytes(raw, columns, f"{symbol} {kind}")
        content = bar_content_digest(rows) if kind == "bars" else event_content_digest(rows)
        if content != entry["content_digest"]:
            raise GuardError(f"{symbol} {kind}: content digest does not match the manifest")
        if len(rows) != entry["row_count"]:
            raise GuardError(f"{symbol} {kind}: row count differs from the manifest")
        if vintage.scope == "train-1":
            date_key = "date" if kind == "bars" else "ex_date"
            for row in rows:
                if row[date_key] > cutoff:
                    raise GuardError(f"{symbol} {kind}: a row after the cutoff is present")
        if kind == "bars":
            try:
                bars[symbol] = tuple(row_to_bar(r, symbol=symbol) for r in rows)
            except BarPriceFormatError as exc:
                raise GuardError(str(exc)) from exc
        else:
            divs, spl, terms = rows_to_events(symbol, rows)
            dividends[symbol], splits[symbol] = divs, spl
            if terms:
                terminations[symbol] = terms[0]
    snap_digest = hash_canonical({"generation_digest": manifest["generation_digest"],
                                  "calendar_sha256": calendar_hash})
    if snap_digest != vintage.snapshot_digest:
        raise GuardError("the snapshot digest differs from the vintage entry")
    start = min((b[0].day for b in bars.values() if b), default=TRAIN_CUTOFF)
    history = History(calendar=calendar, start=start, bars=bars, dividends=dividends,
                      splits=splits, terminations=terminations)
    return manifest["files"], snap_digest, history, manifest


_COUNT_KEYS = ("regular", "no_trade", "no_eligible_price", "in_band", "price_gap",
               "missing_kibot_bar", "vendor_bar_without_price")
_PERMITTED = {"price_gap": ("confirm_reported_value", "correct_fact"),
              "missing_kibot_bar": ("confirm_reported_value",)}


class _MalformedReport(GuardError):
    """An accepted report whose content the guard cannot read."""


_PRICE_FIELDS = ("open", "close")
_REASONS = ("price_gap", "missing_kibot_bar", "vendor_bar_without_price")
_BOUND_BAR_KEYS = frozenset({"symbol", "session", "delivered_bar_digest", "second_source"})
_SECOND_SOURCE_KEYS = frozenset({"open", "close"})
_RECEIPT_SCHEMA8_KEYS = frozenset({
    "number", "snapshot_digest", "acceptance_report_digest", "scope", "bound_bars",
})
Digest = NewType("Digest", str)


@dataclass(frozen=True, slots=True)
class BoundBar:
    symbol: str
    session: date
    delivered_bar_digest: Digest
    second_source: tuple[Decimal, Decimal] | None


@dataclass(frozen=True, slots=True)
class _DeliveredCheck:
    check3_by_digest: Mapping[Digest, tuple[str, date]]
    check3_by_session: Mapping[tuple[str, date], Digest]
    raw_gap_by_field: Mapping[tuple[str, date, str], Digest]


@dataclass(frozen=True, slots=True)
class _LegacySupply:
    record_digest: Digest
    replacement_digest: Digest


@dataclass(frozen=True, slots=True)
class ReportSupply(_LegacySupply):
    entry_digest: Digest


@dataclass(frozen=True, slots=True)
class _LegacyCorrection(_LegacySupply):
    symbol: str
    day: date
    field: str


@dataclass(frozen=True, slots=True)
class ReportCorrection(_LegacyCorrection):
    entry_digest: Digest
    kind: str
    old_value: Decimal
    new_value: Decimal
    finding_digests: tuple[Digest, ...]


@dataclass(frozen=True, slots=True)
class _Disposition:
    entry_digest: Digest
    kind: str


@dataclass(frozen=True, slots=True)
class ReportFinding:
    digest: Digest
    record_digest: Digest
    symbol: str
    session: date
    field: str
    reason: str
    dispositions: tuple[_Disposition, ...]


@dataclass(frozen=True, slots=True)
class ReportApplied(ReportSupply):
    final_bar_digest: Digest
    kind: str
    symbol: str
    session: date
    field: str
    finding_digests: tuple[Digest, ...]


@dataclass(frozen=True, slots=True)
class VisibleIssue:
    check: int
    symbol: str
    day: date | None
    detail: str
    is_flag: bool
    record_digest: Digest


@dataclass(frozen=True, slots=True)
class _Rule:
    second_source: str
    fields: tuple[str, ...]
    gross_error_limit_bps: str
    scope: str
    missing_second_source_bar: str


@dataclass(frozen=True, slots=True)
class _FixedClose:
    symbol: str
    session: date
    value: Decimal
    outcome: str


@dataclass(frozen=True, slots=True)
class AcceptedReport:
    registration_id: str
    registration_sha256: str
    vendor_hosts: tuple[str, ...]
    supplies: tuple[_LegacySupply, ...]
    corrections: tuple[_LegacyCorrection, ...]
    digest: str


@dataclass(frozen=True, slots=True)
class _Schema3Report(AcceptedReport):
    supplies: tuple[ReportSupply, ...]
    corrections: tuple[ReportCorrection, ...]
    schema: str
    passing: bool
    scope: str
    source: str
    plan: str
    snapshot_digest: Digest
    visible_issues: tuple[VisibleIssue, ...]
    fixed_close: _FixedClose
    rule: _Rule
    inputs: frozenset[str]
    counts: Mapping[str, Mapping[str, Mapping[str, int]]]
    findings: tuple[ReportFinding, ...]
    applied: tuple[ReportApplied, ...]


@dataclass(frozen=True, slots=True)
class _Field:
    """A JSON value and its location. Only the parser has access to raw values."""
    value: object
    path: str
    label: str = "acceptance report"

    def invalid(self) -> _MalformedReport:
        safe_path = ascii(self.path)[1:-1]
        return _MalformedReport(f"invalid {self.label} field {safe_path}")

    def keys(self) -> frozenset[str]:
        if not isinstance(self.value, dict):
            raise self.invalid()
        return frozenset(self.value)

    def __getitem__(self, name: str) -> _Field:
        if not isinstance(self.value, dict):
            raise self.invalid()
        child = _Field(self.value.get(name), f"{self.path}.{name}", self.label)
        if name not in self.value:
            raise child.invalid()
        return child

    def items(self) -> tuple[_Field, ...]:
        if not isinstance(self.value, list):
            raise self.invalid()
        return tuple(_Field(v, f"{self.path}[{i}]", self.label) for i, v in enumerate(self.value))

    def text(self, choices: tuple[str, ...] = ()) -> str:
        if not isinstance(self.value, str) or (choices and self.value not in choices):
            raise self.invalid()
        return self.value

    def texts(self) -> tuple[str, ...]:
        return tuple(v.text() for v in self.items())

    def digest(self) -> Digest:
        value = self.text()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", value):
            raise self.invalid()
        return Digest(value)

    def digests(self) -> tuple[Digest, ...]:
        values = tuple(v.digest() for v in self.items())
        if not 1 <= len(values) <= 2 or len(set(values)) != len(values):
            raise self.invalid()
        return values

    def boolean(self) -> bool:
        if not isinstance(self.value, bool):
            raise self.invalid()
        return self.value

    def count(self) -> int:
        if type(self.value) is not int or self.value < 0:
            raise self.invalid()
        return self.value

    def day(self) -> date:
        value = self.text()
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise self.invalid()
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise self.invalid() from exc

    def price(self) -> Decimal:
        value = self.text()
        try:
            return parse_report_price(value)
        except ValueError as exc:
            raise self.invalid() from exc


def _year_counts(years: _Field) -> Mapping[str, Mapping[str, int]]:
    result = {}
    for year in years.keys():
        if not re.fullmatch(r"[0-9]{4}", year):
            raise years.invalid()
        counts = years[year]
        if counts.keys() != set(_COUNT_KEYS):
            raise counts.invalid()
        result[year] = MappingProxyType({key: counts[key].count() for key in _COUNT_KEYS})
    return MappingProxyType(result)


def _parse_correction(c: _Field) -> ReportCorrection:
    return ReportCorrection(
        c["record_digest"].digest(), c["replacement_digest"].digest(), c["symbol"].text(),
        c["day"].day(), c["field"].text(_PRICE_FIELDS), c["entry_digest"].digest(),
        c["kind"].text(("correct_fact",)), c["old_value"].price(), c["new_value"].price(),
        c["finding_digests"].digests(),
    )


def _parse_finding(f: _Field) -> ReportFinding:
    return ReportFinding(
        f["digest"].digest(), f["record_digest"].digest(), f["symbol"].text(),
        f["session"].day(), f["field"].text(_PRICE_FIELDS), f["reason"].text(_REASONS),
        tuple(_Disposition(d["entry_digest"].digest(), d["kind"].text()) for d in f["dispositions"].items()),
    )


def _parse_applied(a: _Field) -> ReportApplied:
    return ReportApplied(
        a["record_digest"].digest(), a["replacement_digest"].digest(), a["entry_digest"].digest(),
        a["final_bar_digest"].digest(), a["kind"].text(("confirm_reported_value", "correct_fact")),
        a["symbol"].text(), a["session"].day(), a["field"].text(_PRICE_FIELDS),
        a["finding_digests"].digests(),
    )


def _parse_fields(doc: _Field, *, schema8: bool) -> AcceptedReport:
    reg = doc["registration"]
    name, sha = reg["id"].text(), reg["sha256"].text()
    if not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise reg["sha256"].invalid()
    hosts = doc["vendor_hosts"].texts()
    supplies, corrections = doc["supplies"].items(), doc["corrections"].items()
    if not schema8:
        return AcceptedReport(
            name, sha, hosts,
            tuple(_LegacySupply(s["record_digest"].digest(), s["replacement_digest"].digest()) for s in supplies),
            tuple(_LegacyCorrection(c["record_digest"].digest(), c["replacement_digest"].digest(),
                                    c["symbol"].text(), c["day"].day(), c["field"].text(_PRICE_FIELDS))
                  for c in corrections),
            hash_canonical(doc.value),
        )
    visible = tuple(VisibleIssue(
        v["check"].count(), v["symbol"].text(), None if v["day"].value is None else v["day"].day(),
        v["detail"].text(), v["is_flag"].boolean(), v["record_digest"].digest(),
    ) for v in doc["visible_issues"].items())
    if len(visible) != doc["visible_count"].count():
        raise doc["visible_count"].invalid()
    fc = doc["fixed_close"]
    block = doc["second_source_check"]
    rule = block["rule"]
    if rule.keys() != {"second_source", "fields", "gross_error_limit_bps", "scope", "missing_second_source_bar"}:
        raise rule.invalid()
    counts = block["counts"]
    return _Schema3Report(
        registration_id=name, registration_sha256=sha, vendor_hosts=hosts,
        supplies=tuple(ReportSupply(s["record_digest"].digest(), s["replacement_digest"].digest(),
                                    s["entry_digest"].digest()) for s in supplies),
        corrections=tuple(_parse_correction(c) for c in corrections),
        schema=doc["schema"].text(), passing=doc["passing"].boolean(), scope=doc["scope"].text(),
        source=doc["source"].text(), plan=doc["plan"].text(), snapshot_digest=doc["snapshot_digest"].digest(),
        visible_issues=visible,
        fixed_close=_FixedClose(fc["symbol"].text(), fc["session"].day(), fc["value"].price(),
                                fc["outcome"].text(("as_delivered", "after_correct_fact"))),
        rule=_Rule(rule["second_source"].text(), rule["fields"].texts(), rule["gross_error_limit_bps"].text(),
                   rule["scope"].text(), rule["missing_second_source_bar"].text()),
        inputs=block["inputs"].keys(),
        counts=MappingProxyType({s: _year_counts(counts[s]) for s in counts.keys()}),
        findings=tuple(_parse_finding(f) for f in block["findings"].items()),
        applied=tuple(_parse_applied(a) for a in block["applied"].items()),
        digest=hash_canonical(doc.value),
    )


def _reject_marked(field: _Field, marker: object) -> None:
    """Locate a duplicate key or invalid number, including in fields the guard ignores."""
    if field.value is marker:
        raise field.invalid()
    if isinstance(field.value, dict):
        for name in field.keys():
            _reject_marked(field[name], marker)
    elif isinstance(field.value, list):
        for child in field.items():
            _reject_marked(child, marker)


def read_accepted_report(path: Path, *, schema8: bool) -> AcceptedReport:
    # JSON hooks see no path. Mark invalid values so we can report their location.
    marker = object()
    malformed = False

    def reject_number(text: str) -> object:
        nonlocal malformed
        malformed = True
        return marker

    def unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
        nonlocal malformed
        result: dict[str, object] = {}
        for key, value in pairs:
            if key in result:
                malformed = True
                result[key] = marker
            else:
                result[key] = value
        return result

    try:
        raw: object = json.loads(path.read_text("utf-8"), parse_float=reject_number,
                                 parse_constant=reject_number, object_pairs_hook=unique_object)
        doc = _Field(raw, "report.json")
        if malformed:
            _reject_marked(doc, marker)
        return _parse_fields(doc, schema8=schema8)
    except _MalformedReport:
        raise
    except (ValueError, RecursionError, OSError) as exc:
        raise _MalformedReport("cannot read report.json") from exc


def read_bound_bars(data: object) -> tuple[BoundBar, ...]:
    """Parse ``bound_bars`` from a schema-8 ``vintage_accepted`` ledger record (G1)."""
    root = _Field(data, "vintage_accepted.data", label="ledger")
    keys = root.keys()
    if "bound_bars" not in keys:
        raise root["bound_bars"].invalid()
    if keys != _RECEIPT_SCHEMA8_KEYS:
        raise root.invalid()
    rows: list[BoundBar] = []
    previous: tuple[str, date] | None = None
    for item in root["bound_bars"].items():
        if item.keys() != _BOUND_BAR_KEYS:
            raise item.invalid()
        symbol = item["symbol"].text()
        if not symbol:
            raise item["symbol"].invalid()
        session = item["session"].day()
        delivered_digest = item["delivered_bar_digest"].digest()
        ss_field = item["second_source"]
        if ss_field.value is None:
            second: tuple[Decimal, Decimal] | None = None
        else:
            if ss_field.keys() != _SECOND_SOURCE_KEYS:
                raise ss_field.invalid()
            second = (ss_field["open"].price(), ss_field["close"].price())
        key = (symbol, session)
        if previous is not None and key <= previous:
            raise item.invalid()
        previous = key
        rows.append(BoundBar(symbol, session, delivered_digest, second))
    return tuple(rows)


def _schema8_report_errors(doc: _Schema3Report, prereg: Prereg, vintage: Vintage, manifest: Mapping[str, object],
                           history: History, resolutions: tuple[Resolution, ...],
                           bound_bars: tuple[BoundBar, ...]) -> list[str]:
    """Check a schema-8 acceptance report against the snapshot, resolutions, and bound bars.

    The guard reads no second-source file. It repeats check 12 on the bound bars from the
    ``vintage_accepted`` ledger record (G2 to G7) and reconciles the report with the
    snapshot and committed resolutions. An incomplete report fails, also when its digest
    equals the vintage entry."""
    from trada.data.quality import check_fixed_close, entry_digest
    errors: list[str] = []
    if doc.schema != "trada/acceptance/3" or doc.passing is not True:
        return ["the acceptance report is not a passing schema-3 report"]
    if doc.snapshot_digest != vintage.snapshot_digest or doc.scope != vintage.scope:
        errors.append("the acceptance report names another snapshot or scope")
    # The vendor identity comes from the accepted vintage (draft section 4).
    if not (vintage.source == doc.source == manifest.get("source")
            and vintage.plan == doc.plan == manifest.get("plan")):
        errors.append("the source or plan of the vintage, the report and the snapshot differ")
    if not doc.vendor_hosts:
        errors.append("the acceptance report has an empty vendor host list")
    acc = prereg.acceptance
    # 2. The fixed-close control passes on the snapshot rows, and its block is present.
    fc = doc.fixed_close
    if (fc.symbol != acc["fixed_close_symbol"] or fc.session.isoformat() != acc["fixed_close_session"]
            or fc.value != acc["fixed_close_usd"]):
        errors.append("the acceptance report has no valid fixed_close block")
    failure = check_fixed_close(history, acc["fixed_close_symbol"],
                                date.fromisoformat(acc["fixed_close_session"]), acc["fixed_close_usd"])
    if failure:
        errors.append(failure)
    fixed_session = date.fromisoformat(acc["fixed_close_session"])
    has_fixed_close_correction = any(
        c.symbol == acc["fixed_close_symbol"] and c.day == fixed_session and c.field == "close"
        for c in doc.corrections
    )
    expected_outcome = "after_correct_fact" if has_fixed_close_correction else "as_delivered"
    if fc.outcome != expected_outcome:
        errors.append("the acceptance report fixed_close.outcome does not match the corrections")
    rule = _Rule(acc["second_source"], tuple(acc["second_source_fields"]), str(acc["gross_error_limit_bps"]),
                 acc["second_source_scope"], acc["missing_second_source_bar"])
    if doc.rule != rule:
        errors.append("the second_source_check rule differs from the registration")
    # 4. The inputs and the counts name each required symbol and each year of its bars.
    required = list(prereg.symbols)
    if prereg.risk_free_proxy and prereg.risk_free_proxy not in required:
        required.append(prereg.risk_free_proxy)
    counts = doc.counts
    if doc.inputs != set(required):
        errors.append("the second_source_check inputs do not name each required symbol")
    if set(counts) != set(required) or set(history.symbols) != set(required):
        errors.append("the second_source_check counts do not name each required symbol")
        return errors
    findings, applied = doc.findings, doc.applied
    finding_by_digest = {f.digest: f for f in findings}
    if len(finding_by_digest) != len(findings):
        errors.append("the second_source_check holds 2 findings with the same digest")
        return errors
    by_year = Counter((f.symbol, str(f.session.year), f.reason) for f in findings)
    # 5 and 6. The counts reconcile with the snapshot bars of all classes.
    for symbol in required:
        snap: dict[str, dict[str, int]] = {}
        for bar in history.bars_of(symbol):
            year = snap.setdefault(str(bar.day.year), {"regular": 0, "no_trade": 0, "no_eligible_price": 0})
            year[bar.bar_class] += 1
        given = counts[symbol]
        extra = {k[1] for k in by_year if k[0] == symbol} - set(snap)
        if extra:
            errors.append(f"the findings of {symbol} name a year with no snapshot bar")
        if set(given) != set(snap):
            errors.append(f"the second_source_check counts of {symbol} omit or add a year")
            continue
        for year, classes in snap.items():
            c = given[year]
            bars = sum(classes.values())
            if any(c[k] != classes[k] for k in classes):
                errors.append(f"the bar counts of {symbol} {year} differ from the snapshot")
            if (c["in_band"] + c["price_gap"] + c["missing_kibot_bar"]
                    + 2 * c["vendor_bar_without_price"]) != 2 * bars:
                errors.append(f"the field counts of {symbol} {year} do not reconcile with the snapshot")
            if c["in_band"] + c["price_gap"] > 2 * classes["regular"]:
                errors.append(f"the compared fields of {symbol} {year} exceed the regular bars")
            if any(by_year.get((symbol, year, reason), 0) != c[reason]
                   for reason in ("price_gap", "missing_kibot_bar", "vendor_bar_without_price")):
                errors.append(f"the findings of {symbol} {year} do not equal the counts")
    # 8 (criteria 8 to 10). Each disposition matches its applied entry in both directions.
    applied_by_digest = {a.entry_digest: a for a in applied}
    if len(applied_by_digest) != len(applied):
        return errors + ["the applied list holds a repeated entry"]
    disposition_entries: dict[Digest, Digest] = {}
    for f in findings:
        dispositions = f.dispositions
        if len(dispositions) != 1:
            errors.append(f"finding {f.digest}: it needs exactly 1 disposition")
            continue
        d = dispositions[0]
        disposition_entries[f.digest] = d.entry_digest
        a = applied_by_digest.get(d.entry_digest)
        if (a is None or a.kind != d.kind
                or d.kind not in _PERMITTED.get(f.reason, ())
                or f.digest not in a.finding_digests
                or a.symbol != f.symbol or a.session != f.session
                or a.field != f.field):
            errors.append(f"finding {f.digest}: its disposition does not match an applied entry")
    committed = {entry_digest(r): r for r in resolutions}
    delivered = _check_delivered_bars(history, prereg, doc, bound_bars, errors)

    def is_check3_flag(digest: Digest, symbol: str, session: date) -> bool:
        return delivered.check3_by_digest.get(digest) == (symbol, session)

    errors.extend(_corrections_errors(doc.corrections, applied_by_digest, finding_by_digest,
                                      delivered, committed))
    for a in applied:
        named = a.finding_digests
        own = [d for d in named if d in finding_by_digest]
        other = [d for d in named if d not in finding_by_digest]
        # Only 1 shared entry is permitted: a check-3 flag and a measured check-12 finding
        # of the same corrected close (criterion 9).
        if len(own) != 1 or (other and not (a.kind == "correct_fact"
                                            and a.field == "close" and len(other) == 1)):
            errors.append(f"applied entry {a.entry_digest}: it must clear exactly 1 check-12 finding")
            continue
        # The first finding digest is the finding that the committed entry names (criterion 8).
        if named[0] != a.record_digest:
            errors.append(f"applied entry {a.entry_digest}: its first finding digest is not "
                          f"the record digest of the entry")
            continue
        # A joined digest is the check-3 flag of the same close, on the delivered bar.
        if other:
            if not is_check3_flag(other[0], a.symbol, a.session):
                errors.append(f"applied entry {a.entry_digest}: its joined digest is not the "
                              f"check-3 flag of its close")
                continue
        if disposition_entries.get(own[0]) != a.entry_digest:
            errors.append(f"applied entry {a.entry_digest}: its finding names another entry")
        # 7. Each applied entry equals 1 committed entry.
        r = committed.get(a.entry_digest)
        if (r is None or r.kind != a.kind or r.field != a.field
                or r.record_digest != a.record_digest
                or r.replacement_digest != a.replacement_digest):
            errors.append(f"applied entry {a.entry_digest}: it differs from the committed entry")
            continue
        # The final bar digest equals the content digest of that bar in the snapshot.
        bar = history.bar_on(a.symbol, a.session)
        if bar is None or bar_content_digest([bar_to_row(bar)]) != a.final_bar_digest:
            errors.append(f"applied entry {a.entry_digest}: the final bar digest differs from the snapshot")
    # Each committed check-12 confirmation is in the applied list.
    applied_digests = set(applied_by_digest)
    for digest, r in committed.items():
        if r.kind == "confirm_reported_value" and r.field and digest not in applied_digests:
            errors.append(f"resolution {r.record_digest}: the committed check-12 entry is not applied in the report")
    return errors


def _check_delivered_bars(history: History, prereg: Prereg, report: _Schema3Report,
                          bound_bars: tuple[BoundBar, ...],
                          errors: list[str]) -> _DeliveredCheck:
    """Restore all delivered fields together and check G2, G3, G4, and delivered check-3 flags."""
    from trada.data.quality import REASON_PRICE_GAP, large_move_flags, second_source_bar_findings

    restored: dict[tuple[str, date], Bar] = {}
    seen: set[tuple[str, date, str]] = set()
    for i, c in enumerate(report.corrections):
        key = (c.symbol, c.day)
        if (*key, c.field) in seen:
            raise _MalformedReport(f"corrections[{i}] repeats a corrected field")
        seen.add((*key, c.field))
        bar = history.bar_on(*key)
        if bar is None:
            errors.append(f"corrections[{i}] names no snapshot bar")
            continue
        final = bar.open if c.field == "open" else bar.close
        if c.new_value != final:
            errors.append(f"corrections[{i}].new_value differs from the snapshot")
        if c.old_value == final:
            errors.append(f"corrections[{i}].old_value equals the snapshot")
        previous = restored.get(key, bar)
        restored[key] = (replace(previous, open=c.old_value) if c.field == "open"
                         else replace(previous, close=c.old_value))

    bound_keys = {(row.symbol, row.session) for row in bound_bars}
    report_keys = {(f.symbol, f.session) for f in report.findings} | {(c.symbol, c.day) for c in report.corrections}
    if bound_keys != report_keys:
        errors.append("the bound_bars set differs from the report findings and corrections")

    limit_bps = prereg.acceptance["gross_error_limit_bps"]
    computed_raw: Counter[tuple[str, str, date | None, str, str, str]] = Counter()
    raw_gap_by_field: dict[tuple[str, date, str], Digest] = {}
    for i, row in enumerate(bound_bars):
        key = (row.symbol, row.session)
        raw = restored.get(key) or history.bar_on(*key)
        if raw is None or bar_content_digest([bar_to_row(raw)]) != row.delivered_bar_digest:
            errors.append(f"bound_bars[{i}].delivered_bar_digest differs from the delivered bar")
            if raw is None:
                continue
        try:
            bar_issues = second_source_bar_findings(row.symbol, raw, row.second_source, limit_bps)
        except (ValueError, ArithmeticError) as exc:
            raise _MalformedReport("the delivered prices cannot be checked") from exc
        for issue in bar_issues:
            inputs = issue.inputs or {}
            field = str(inputs["field"])
            reason = str(inputs["reason"])
            bar_digest_val = str(inputs["bar_digest"])
            computed_raw[(issue.record_digest, issue.symbol, issue.day, field, reason, bar_digest_val)] += 1
            if reason == REASON_PRICE_GAP and issue.day is not None:
                raw_gap_by_field[(issue.symbol, issue.day, field)] = Digest(issue.record_digest)
    reported_raw = Counter(
        (str(f.digest), f.symbol, f.session, f.field, f.reason, str(f.record_digest))
        for f in report.findings
    )
    if computed_raw != reported_raw:
        errors.append("the raw check-12 findings differ from the bound bars")

    check3_by_digest: dict[Digest, tuple[str, date]] = {}
    check3_by_session: dict[tuple[str, date], Digest] = {}
    if restored:
        for symbol in history.symbols:
            bars = tuple(restored.get((symbol, b.day), b) for b in history.bars_of(symbol))
            try:
                issues = large_move_flags(symbol, bars, history.splits.get(symbol, ()), prereg.quality)
            except ArithmeticError as exc:
                raise _MalformedReport("the delivered prices cannot be checked") from exc
            for issue in issues:
                if issue.day is not None:
                    digest = Digest(issue.record_digest)
                    check3_by_digest[digest] = (symbol, issue.day)
                    check3_by_session[(symbol, issue.day)] = digest
    return _DeliveredCheck(check3_by_digest, check3_by_session, raw_gap_by_field)


def _corrections_errors(corrections: tuple[ReportCorrection, ...], applied_by_digest: dict[Digest, ReportApplied],
                        finding_by_digest: dict[Digest, ReportFinding],
                        delivered: _DeliveredCheck,
                        committed: dict[str, Resolution]) -> list[str]:
    """The corrections list agrees with the applied list and the findings (criteria 8 and
    9, and G7 complete join), in both orders of a joined entry. Each correction names its
    own record digest first and its finding digests equal the expected set from G4 and
    the delivered check-3 flags. A correction that names a finding is applied with the
    same entry digest, record digest, field, session and the same finding digests in the
    same order. Each applied correction is in the corrections list. Each correction, also
    one that clears only a check-3 flag and is not applied, equals a committed
    correct_fact entry before it may clear a flag."""
    errors: list[str] = []
    seen: set[Digest] = set()
    for c in corrections:
        named = c.finding_digests
        where = f"correction {c.entry_digest}"
        r = committed.get(c.entry_digest)
        if (r is None or r.kind != "correct_fact" or r.record_digest != c.record_digest
                or r.replacement_digest != c.replacement_digest or r.field != c.field
                or r.symbol != c.symbol or r.session != c.day.isoformat()):
            errors.append(f"{where}: it is not a committed correct_fact entry")
            continue
        if named[0] != c.record_digest:
            errors.append(f"{where}: its first finding digest is not the record digest of the entry")
            continue
        expected: set[Digest] = set()
        gap = delivered.raw_gap_by_field.get((c.symbol, c.day, c.field))
        if gap is not None:
            expected.add(gap)
        if c.field == "close":
            flag3 = delivered.check3_by_session.get((c.symbol, c.day))
            if flag3 is not None:
                expected.add(flag3)
        own = [d for d in named if d in finding_by_digest]
        other = [d for d in named if d not in finding_by_digest]
        if (set(named) != expected
                or len(own) > 1 or len(other) > 1
                or (other and c.field != "close")
                or any(finding_by_digest[d].field != c.field
                       or finding_by_digest[d].symbol != c.symbol
                       or finding_by_digest[d].session != c.day for d in own)
                or any(delivered.check3_by_digest.get(d) != (c.symbol, c.day) for d in other)):
            errors.append(f"{where}: its finding digests do not match the findings and the check-3 flags")
            continue
        a = applied_by_digest.get(c.entry_digest)
        if not own:
            if a is not None:
                errors.append(f"{where}: it clears no check-12 finding but is applied")
            continue
        seen.add(c.entry_digest)
        if (a is None or a.kind != c.kind or a.record_digest != c.record_digest
                or a.field != c.field or a.symbol != c.symbol
                or a.session != c.day or a.finding_digests != named):
            errors.append(f"{where}: it differs from its applied entry")
    for digest, a in applied_by_digest.items():
        if a.kind == "correct_fact" and digest not in seen:
            errors.append(f"applied entry {digest}: it is not in the corrections list")
    return errors


def _visible_errors(report: _Schema3Report, issues: tuple[QualityIssue, ...], history: History,
                    bound_bars: tuple[BoundBar, ...], limit_bps: Decimal) -> list[str]:
    """Compare visible check-3 and check-12 issues one to one on the snapshot bars (G5)."""
    from trada.data.quality import second_source_bar_findings

    expected: Counter[tuple[int, str, str, date | None, str, bool]] = Counter(
        (i.check, i.record_digest, i.symbol, i.day, i.detail, i.is_flag)
        for i in issues if i.check == 3
    )
    for row in bound_bars:
        bar = history.bar_on(row.symbol, row.session)
        if bar is None:
            continue
        try:
            bar_issues = second_source_bar_findings(row.symbol, bar, row.second_source, limit_bps)
        except (ValueError, ArithmeticError) as exc:
            raise _MalformedReport("the snapshot prices cannot be checked") from exc
        for i in bar_issues:
            expected[(12, i.record_digest, i.symbol, i.day, i.detail, i.is_flag)] += 1
    shown: Counter[tuple[int, str, str, date | None, str, bool]] = Counter(
        (v.check, str(v.record_digest), v.symbol, v.day, v.detail, v.is_flag)
        for v in report.visible_issues if v.check in (3, 12)
    )
    differences = {key[0] for key in shown.keys() | expected.keys() if shown[key] != expected[key]}
    errors: list[str] = []
    if 3 in differences:
        errors.append("the visible check-3 issues differ from the snapshot")
    if 12 in differences:
        errors.append("the visible check-12 issues differ from the snapshot")
    return errors


def _quality_errors(history: History, prereg: Prereg, resolutions: tuple[Resolution, ...], research: Path, *,
                    vendor_hosts: tuple[str, ...] = (), source_url_validator: Callable[..., str] | None = None,
                    accepted: AcceptedReport | None = None, resolutions_file: str = "",
                    bound_bars: tuple[BoundBar, ...] | None = None) -> list[str]:
    """The same bounded quality checks as acceptance, including the SHV first session,
    check 11 with the calendar close, and verified confirmations (review 8 / SME 5, 9).
    The shared source_url validator is injected by the real-backtest handler (X1). The
    snapshot already holds the completed split rows and corrected bars (items 17, 20);
    each supply and correction in the resolutions file must match one the acceptance
    report applied, and a corrected bar counts as confirmed for check 3."""
    from trada.data.quality import (run_quality_checks, verify_confirmations,
                                    confirmed_correction_issues, split_ratio_lines,
                                    CHECK_SPLIT_RATIO, SHV_FIRST_SESSION)
    errors: list[str] = []
    required_symbols = tuple(prereg.symbols)
    symbol_starts: dict[str, date] = {}
    shv = prereg.risk_free_proxy
    if shv:
        if shv not in required_symbols:
            required_symbols = required_symbols + (shv,)
        symbol_starts[shv] = SHV_FIRST_SESSION
    try:
        report = run_quality_checks(history, prereg.quality, required_start=prereg.history_start,
                                    required_end=TRAIN_CUTOFF, required_symbols=required_symbols,
                                    symbol_starts=symbol_starts, notice_check=True)
        verified, conf_errors = verify_confirmations(resolutions, report, history,
                                                     research / "acceptance", cutoff=TRAIN_CUTOFF,
                                                     vendor_hosts=vendor_hosts,
                                                     fee_sha256=prereg.fees.document_sha256,
                                                     source_url_validator=source_url_validator)
        errors.extend(conf_errors)
        from trada.data.quality import entry_digest
        reported_supplies = accepted.supplies if accepted else ()
        reported_corrections = accepted.corrections if accepted else ()
        if isinstance(accepted, _Schema3Report):
            if bound_bars is not None:
                errors.extend(_visible_errors(accepted, report.issues, history, bound_bars,
                                              prereg.acceptance["gross_error_limit_bps"]))
            if len({s.entry_digest for s in accepted.supplies}) != len(accepted.supplies):
                return errors + ["duplicate supply entry_digest"]
        if len({s.record_digest for s in reported_supplies}) != len(reported_supplies):
            return errors + ["duplicate supply record_digest"]
        if len({c.record_digest for c in reported_corrections}) != len(reported_corrections):
            return errors + ["duplicate correction record_digest"]

        supplies: dict[str, _LegacySupply] = {s.record_digest: s for s in reported_supplies}
        corrections: dict[str, _LegacyCorrection] = {c.record_digest: c for c in reported_corrections}
        corrected_bars: list[tuple[str, date, str]] = []
        applied_supplies: list[Resolution] = []
        for res in resolutions:
            if res.kind == "supply_missing_fact":
                supply = supplies.pop(res.record_digest, None)
                if (supply is None or supply.replacement_digest != res.replacement_digest
                        or (isinstance(supply, ReportSupply) and supply.entry_digest != entry_digest(res))):
                    errors.append(f"resolution {res.record_digest}: supply_missing_fact was not applied at acceptance")
                else:
                    applied_supplies.append(res)
            elif res.kind == "correct_fact":
                correction = corrections.pop(res.record_digest, None)
                if (correction is None or correction.replacement_digest != res.replacement_digest
                        or (isinstance(correction, ReportCorrection) and
                            (correction.entry_digest != entry_digest(res) or correction.field != res.field
                             or correction.symbol != res.symbol or correction.day.isoformat() != res.session))):
                    errors.append(f"resolution {res.record_digest}: correct_fact was not applied at acceptance")
                else:
                    corrected_bars.append((correction.symbol, correction.day, correction.field))
        for digest in supplies:
            errors.append(f"supply {digest}: no committed supply_missing_fact entry")
        for digest in corrections:
            errors.append(f"correction {digest}: no committed correct_fact entry")
        unresolved = confirmed_correction_issues(report.unresolved(verified), corrected_bars)
        # A check-13 issue gives the split line and the line of its accepted supply, if any.
        for issue in unresolved:
            if issue.check == CHECK_SPLIT_RATIO:
                errors.extend(split_ratio_lines(issue, tuple(applied_supplies), resolutions_file))
        others = [i for i in unresolved if i.check != CHECK_SPLIT_RATIO]
        if not report.field_definitions_ok or others:
            errors.append(f"data quality: {[i.detail for i in others]}")
    except Exception as exc:
        errors.append(f"the quality check failed: {exc}")
    return errors


def check_fetch_authorization(*, prereg_dir: str | Path, research_dir: str | Path,
                              package_dir: str | Path, registration_id: str,
                              limits: Limits | None = None,
                              sizing_config: SizingConfig | None = None,
                              need_ledger: bool = True,
                              requested_path: str | Path | None = None) -> tuple[list[str], Any]:
    """A.11 / Q1: fetch needs the approval (commit 2), the reviewed build (commit 3) and
    a ledger whose genesis matches the registration. It does NOT need a vintage. The
    registration, evidence and initial resolutions hashes must equal the approval, and
    the running build and effective settings must equal the newest build entry (item 12,
    review 7 / SME 11). A requested registration file must equal the approved bytes (B1).
    Return (errors, approved registration); fetch uses that object and never reopens the
    file (X4, review 5). The registration is None when it cannot be loaded."""
    errors: list[str] = []
    research = Path(research_dir)
    try:
        paths = registration_paths(prereg_dir, registration_id)
        prereg = load_registration(paths.registration)
        if prereg.id != registration_id:
            raise PreregError(f"the registration file {paths.registration.name} holds the id {prereg.id!r}")
    except (PreregError, OSError) as exc:
        return [f"the registration is missing or invalid: {exc}"], None
    errors.extend(_requested_registration_errors(requested_path, prereg))
    try:
        approval = load_approval(paths.approval)
        errors.extend(_approved_inputs_errors(paths, prereg, approval))
    except (PreregError, OSError) as exc:
        errors.append(f"the approval is missing or invalid: {exc}")
    build_errors, _ = _build_errors(prereg, paths, Path(package_dir), limits, sizing_config)
    errors.extend(build_errors)
    if need_ledger:
        try:
            from trada.research.ledger import Ledger, verify_records
            from trada.clock import SystemClock
            ledger = Ledger(research, SystemClock())
            records = ledger.records()
            ok, detail = verify_records(records)
            if not ok:
                errors.append(f"the ledger chain is broken: {detail}")
            first = records[0] if records else None
            if not isinstance(first, Mapping) or first.get("type") != "genesis":
                errors.append("the ledger has no genesis record")
            else:
                g = first.get("data")
                if (not isinstance(g, Mapping) or g.get("registration") != prereg.id
                        or g.get("registration_sha256") != prereg.sha256):
                    errors.append("the ledger identity does not match the registration")
        except Exception as exc:
            errors.append(f"the ledger check failed: {exc}")
    return errors, prereg


def _is_positive_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@dataclass(frozen=True, slots=True)
class VintageReceiptRecord:
    seq: int
    number: int
    record: Mapping[str, object]
    data: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class VintageReceiptsCheck:
    receipts: tuple[VintageReceiptRecord, ...]
    numbers: frozenset[int]
    duplicate_numbers: frozenset[int]
    malformed: bool
    non_mapping: bool


def check_vintage_accepted_receipts(ledger_records: Sequence[object]) -> VintageReceiptsCheck:
    """Validate ``vintage_accepted`` receipt numbers across ledger records (G1)."""
    receipts: list[VintageReceiptRecord] = []
    seen_numbers: set[int] = set()
    duplicate_numbers: set[int] = set()
    malformed = False
    non_mapping = False

    for record in ledger_records:
        if not isinstance(record, Mapping):
            non_mapping = True
            continue
        if record.get("type") != "vintage_accepted":
            continue
        seq = record.get("seq")
        data = record.get("data")
        if not _is_positive_int(seq) or not isinstance(data, Mapping):
            malformed = True
            continue
        number = data.get("number")
        if not _is_positive_int(number):
            malformed = True
            continue
        if number in seen_numbers:
            duplicate_numbers.add(number)
        seen_numbers.add(number)
        receipts.append(VintageReceiptRecord(seq=seq, number=number, record=record, data=data))

    return VintageReceiptsCheck(
        receipts=tuple(receipts),
        numbers=frozenset(seen_numbers),
        duplicate_numbers=frozenset(duplicate_numbers),
        malformed=malformed,
        non_mapping=non_mapping,
    )


def _check_vintage_receipt(ledger_records: Sequence[object] | None,
                           ledger_identity: str | None, vintage: Vintage,
                           errors: list[str]) -> Mapping[str, object] | None:
    """Verify the ledger identity, validate receipt and run_started records, and select the
    unique ``vintage_accepted`` receipt (G1)."""
    if ledger_records is None:
        return None
    if ledger_identity != vintage.ledger_identity:
        errors.append("the ledger identity differs from the vintage entry")

    checked = check_vintage_accepted_receipts(ledger_records)
    receipts = [r for r in checked.receipts if r.number == vintage.number]
    start_records: list[tuple[int, int]] = []
    malformed_start = False

    for record in ledger_records:
        if not isinstance(record, Mapping) or record.get("type") != "run_started":
            continue
        seq = record.get("seq")
        data = record.get("data")
        if not _is_positive_int(seq) or not isinstance(data, Mapping):
            malformed_start = True
            continue
        identity = data.get("identity")
        if not isinstance(identity, Mapping):
            malformed_start = True
            continue
        start_vintage = identity.get("vintage")
        if not _is_positive_int(start_vintage):
            malformed_start = True
            continue
        start_records.append((start_vintage, seq))

    if checked.malformed:
        errors.append("the ledger has a malformed vintage_accepted record")
    if malformed_start:
        errors.append("the ledger has a malformed run_started identity")
    if checked.numbers and max(checked.numbers) != vintage.number:
        errors.append("the committed newest vintage differs from the newest accepted receipt")
    if checked.duplicate_numbers - {vintage.number}:
        errors.append("the ledger has duplicate vintage_accepted records")
    if not receipts:
        errors.append("the ledger has no vintage_accepted record for this vintage")
        return None
    if len(receipts) > 1:
        errors.append("the ledger has more than 1 vintage_accepted record for this vintage")
        return None
    matched = receipts[0]
    if (matched.data.get("snapshot_digest") != vintage.snapshot_digest
            or matched.data.get("acceptance_report_digest") != vintage.acceptance_report_digest
            or matched.data.get("scope") != vintage.scope):
        errors.append("the vintage_accepted receipt does not match the vintage snapshot, report and scope")
    # T62: each run starts after the acceptance of its OWN vintage.
    own_starts = [seq for start_vintage, seq in start_records if start_vintage == vintage.number]
    if own_starts and min(own_starts) <= matched.seq:
        errors.append("a run_started precedes its own vintage_accepted record (T62)")
    return matched.record


def authorize_real_run(*, prereg_dir: str | Path, limits: Limits,
                       sizing_config: SizingConfig | None,
                       allowed_symbols: tuple[str, ...], calendar: ExchangeCalendar,
                       research_dir: str | Path, package_dir: str | Path,
                       window: str, pair: tuple[int, int], registration_id: str,
                       requested_path: str | Path | None = None,
                       source_url_validator=None) -> GuardResult:
    errors: list[str] = []
    research = Path(research_dir)
    # The id selects the 6 files; the code has no default id (draft 3.2).
    paths = registration_paths(prereg_dir, registration_id)

    # The guard itself enforces the PR B window and pair (item 2, R-11).
    if window != "train-1":
        errors.append("the real-data path authorizes only the train-1 window (R-11)")
    if tuple(pair) != (1, 0):
        errors.append("the real-data path authorizes only the pair (1, 0) (R-11)")

    prereg = load_registration(paths.registration)
    if prereg.id != registration_id:
        errors.append(f"the registration file {paths.registration.name} holds the id {prereg.id!r}")
    approval = load_approval(paths.approval)
    resolutions = load_resolutions(paths.resolutions, registration_schema=prereg.schema)
    resolutions_sha256 = resolutions.sha256
    try:
        evidence_sha256 = sha256_hex(paths.evidence.read_bytes())
    except OSError:
        evidence_sha256 = None
    initial_state_digest = hash_canonical({"initial_equity_usd": str(prereg.initial_equity_usd),
                                           "positions": {}, "receivables": [], "pending": []})
    vintages_sha256 = None

    # 1. The registration, evidence and initial resolutions hashes equal the approval,
    #    and the caller's selected file resolves to the same approved bytes (B1).
    errors.extend(_approved_inputs_errors(paths, prereg, approval))
    errors.extend(_requested_registration_errors(requested_path, prereg))

    # 2. PR B applies confirm_reported_value, the split-notice supply_missing_fact and
    #    the close correct_fact (items 7, 17, 20); any other kind stops. The snapshot
    #    holds the completed rows.
    for entry in resolutions.entries:
        if entry.kind not in ("confirm_reported_value", "supply_missing_fact", "correct_fact"):
            errors.append(f"resolution {entry.record_digest}: kind {entry.kind!r} is not applied in PR B")

    # 3. The running source tree and effective settings equal the newest build entry.
    build_errors, build = _build_errors(prereg, paths, Path(package_dir), limits, sizing_config)
    errors.extend(build_errors)

    # 4. The registered limits and sizing equal the loaded config.
    if sizing_config is None:
        errors.append("the config supplies no [sizing] table; the registered sizing is required")
    else:
        try:
            check_limits_and_sizing(prereg, limits, sizing_config, allowed_symbols)
        except Exception as exc:
            errors.append(str(exc))

    # 5. The fold dates equal the calendar dates.
    try:
        check_fold_dates(prereg, calendar)
    except Exception as exc:
        errors.append(str(exc))

    # 5a. Read and verify the ledger chain once before step 6 (G1).
    ledger_records: Sequence[object] | None = None
    ledger_identity: str | None = None
    try:
        from trada.canonical import CanonicalError
        from trada.research.ledger import Ledger, verify_records
        from trada.clock import SystemClock
        ledger = Ledger(research, SystemClock())
        ledger_records = ledger.records()
        ok, detail = verify_records(ledger_records)
        if not ok:
            errors.append(f"the ledger chain is broken: {detail}")
        if ledger_records:
            first = ledger_records[0]
            if isinstance(first, Mapping):
                raw_hash = first.get("hash")
                ledger_identity = raw_hash if isinstance(raw_hash, str) else None
                # L-5: the ledger genesis must name the approved registration used for the run.
                if first.get("type") == "genesis":
                    g = first.get("data")
                    if (not isinstance(g, Mapping) or g.get("registration_sha256") != prereg.sha256
                            or g.get("registration") != prereg.id):
                        errors.append("the ledger genesis names a different registration")
    except CanonicalError:
        errors.append("the ledger chain is broken: invalid ledger value")
    except (OSError, ValueError, RecursionError):
        errors.append("ledger check failed: cannot read the run ledger")
    except Exception as exc:
        errors.append(f"ledger check failed: {type(exc).__name__}")

    # 6. The newest committed vintage entry equals the snapshot, its report and the
    #    ledger vintage_accepted record. The guard reads each file one time (item 5).
    vintage = None
    snapshot_dir = None
    files: tuple[dict, ...] = ()
    acceptance_digest = None
    history = None
    vendor_hosts: tuple[str, ...] = ()
    accepted: AcceptedReport | None = None
    bound: tuple[BoundBar, ...] | None = None
    try:
        vintages = load_vintages(paths.vintages)
        check_registration_names(prereg, vintages=vintages)
        vintages_sha256 = vintages.sha256
        vintage = vintages.newest
        if vintage is None:
            errors.append("no accepted vintage")
        else:
            receipt = _check_vintage_receipt(ledger_records, ledger_identity, vintage, errors)
            if vintage.scope != "train-1":
                errors.append("the guard authorizes only a train-1 vintage in PR B")
            snapshot_dir = research / "snapshots" / f"vintage-{vintage.number}"
            if not snapshot_dir.is_dir():
                errors.append("the research snapshot is missing")
            else:
                verified_files, _, history, _manifest = _verify_snapshot(snapshot_dir, vintage, calendar)
                files = tuple(verified_files)
                report_path = snapshot_dir / "report.json"
                if not report_path.is_file():
                    errors.append("the acceptance report is missing")
                else:
                    accepted = read_accepted_report(report_path, schema8=prereg.schema == "trada/prereg/8")
                    acceptance_digest = accepted.digest
                    vendor_hosts = accepted.vendor_hosts
                    if acceptance_digest != vintage.acceptance_report_digest:
                        errors.append("the acceptance report digest differs from the vintage entry")
                    # L-5: the accepted report must name the approved registration the
                    # run uses, not another registration's vintage.
                    if accepted.registration_sha256 != prereg.sha256 or accepted.registration_id != prereg.id:
                        errors.append("the acceptance report names a different registration")
                    if isinstance(accepted, _Schema3Report) and receipt is not None:
                        bound = read_bound_bars(receipt.get("data"))
                        errors.extend(_schema8_report_errors(
                            accepted, prereg, vintage, _manifest, history, resolutions.entries, bound))
    except (GuardError, FileNotFoundError, OSError, PreregError) as exc:
        errors.append(f"vintage check failed: {exc}")

    # 7. The same bounded quality checks as acceptance, before any run_started record.
    if history is not None and vintage is not None:
        errors.extend(_quality_errors(history, prereg, resolutions.entries, research,
                                      vendor_hosts=vendor_hosts,
                                      source_url_validator=source_url_validator,
                                      accepted=accepted, resolutions_file=paths.resolutions.name,
                                      bound_bars=bound))

    return GuardResult(not errors, tuple(errors), vintage, snapshot_dir, prereg, files,
                       acceptance_digest, resolutions_sha256, evidence_sha256, vintages_sha256,
                       initial_state_digest, history, resolutions.entries, approval, build)