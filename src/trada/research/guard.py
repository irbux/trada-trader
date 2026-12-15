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
from dataclasses import dataclass
from collections import Counter
from collections.abc import Callable
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from trada.canonical import hash_canonical, sha256_hex
from trada.config import Limits, SizingConfig
from trada.data.bars import History
from trada.data.cache import (BAR_COLUMNS, EVENT_COLUMNS, bar_content_digest,
                              event_content_digest, generation_digest, _parse_csv_bytes,
                              row_to_bar, rows_to_events)
from trada.data.calendar import ExchangeCalendar
from trada.data.quality import Resolution
from trada.prereg import (Approval, Prereg, PreregError, RegistrationPaths, check_fold_dates,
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
            bars[symbol] = tuple(row_to_bar(r) for r in rows)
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


def _schema8_report_errors(doc: dict, prereg: Prereg, vintage: Any, manifest: dict,
                           history: History, resolutions) -> list[str]:
    """The guard checks for a schema-8 report (draft 1.5, guard checks 1 to 8, and the
    criteria 7 to 10 of draft section 7). The guard does not read the second-source files
    and does not run check 12 again: it reconciles the accepted report with the snapshot
    and the committed resolutions. An incomplete report fails, also when its digest equals
    the vintage entry."""
    from decimal import Decimal, InvalidOperation
    from trada.data.quality import check_fixed_close, entry_digest
    errors: list[str] = []
    if doc.get("schema") != "trada/acceptance/3" or doc.get("passing") is not True:
        return ["the acceptance report is not a passing schema-3 report"]
    if doc.get("snapshot_digest") != vintage.snapshot_digest or doc.get("scope") != vintage.scope:
        errors.append("the acceptance report names another snapshot or scope")
    # The vendor identity comes from the accepted vintage (draft section 4).
    if not (vintage.source == doc.get("source") == manifest.get("source")
            and vintage.plan == doc.get("plan") == manifest.get("plan")):
        errors.append("the source or plan of the vintage, the report and the snapshot differ")
    if not doc.get("vendor_hosts"):
        errors.append("the acceptance report has an empty vendor host list")
    acc = prereg.acceptance
    # 2. The fixed-close control passes on the snapshot rows, and its block is present.
    fc = doc.get("fixed_close")
    try:
        fc_ok = (isinstance(fc, dict) and fc.get("symbol") == acc["fixed_close_symbol"]
                 and fc.get("session") == acc["fixed_close_session"]
                 and Decimal(str(fc.get("value"))) == acc["fixed_close_usd"]
                 and fc.get("outcome") in ("as_delivered", "after_correct_fact"))
    except InvalidOperation:
        fc_ok = False
    if not fc_ok:
        errors.append("the acceptance report has no valid fixed_close block")
    failure = check_fixed_close(history, acc["fixed_close_symbol"],
                                date.fromisoformat(acc["fixed_close_session"]), acc["fixed_close_usd"])
    if failure:
        errors.append(failure)
    block = doc.get("second_source_check")
    if not isinstance(block, dict):
        errors.append("the acceptance report has no second_source_check block (a skipped comparison)")
        return errors
    # 3. The rule equals the registration.
    rule = {"second_source": acc["second_source"], "fields": list(acc["second_source_fields"]),
            "gross_error_limit_bps": str(acc["gross_error_limit_bps"]),
            "scope": acc["second_source_scope"],
            "missing_second_source_bar": acc["missing_second_source_bar"]}
    if block.get("rule") != rule:
        errors.append("the second_source_check rule differs from the registration")
    # 4. The inputs and the counts name each required symbol and each year of its bars.
    required = list(prereg.symbols)
    if prereg.risk_free_proxy and prereg.risk_free_proxy not in required:
        required.append(prereg.risk_free_proxy)
    inputs, counts = block.get("inputs"), block.get("counts")
    if not isinstance(inputs, dict) or set(inputs) != set(required):
        errors.append("the second_source_check inputs do not name each required symbol")
    if not isinstance(counts, dict) or set(counts) != set(required) or set(history.symbols) != set(required):
        errors.append("the second_source_check counts do not name each required symbol")
        return errors
    findings = block.get("findings")
    applied = block.get("applied")
    if not isinstance(findings, list) or not isinstance(applied, list):
        errors.append("the second_source_check findings or applied list is missing")
        return errors
    # 7. Each raw finding has a unique digest.
    digests = [f.get("digest") for f in findings if isinstance(f, dict)]
    if not all(isinstance(d, str) for d in digests):
        errors.append("the second_source_check holds a finding digest that is not a string")
        return errors
    if len(digests) != len(findings) or len(set(digests)) != len(digests):
        errors.append("the second_source_check holds 2 findings with the same digest")
        return errors
    for f in findings:
        if not all(isinstance(f.get(k), str) for k in ("symbol", "session", "reason", "field", "record_digest")):
            return errors + ["the second_source_check holds a malformed finding"]
    # The findings of each symbol, year and reason; each reason must equal its count.
    by_year: dict[tuple, int] = {}
    for f in findings:
        key = (f["symbol"], f["session"][:4], f["reason"])
        by_year[key] = by_year.get(key, 0) + 1
    # 5 and 6. The counts reconcile with the snapshot bars of all classes.
    for symbol in required:
        snap: dict[str, dict[str, int]] = {}
        for bar in history.bars_of(symbol):
            year = snap.setdefault(str(bar.day.year), {"regular": 0, "no_trade": 0, "no_eligible_price": 0})
            year[bar.bar_class] += 1
        given = counts.get(symbol)
        extra = {k[1] for k in by_year if k[0] == symbol} - set(snap)
        if extra:
            errors.append(f"the findings of {symbol} name a year with no snapshot bar")
        if not isinstance(given, dict) or set(given) != set(snap):
            errors.append(f"the second_source_check counts of {symbol} omit or add a year")
            continue
        for year, classes in snap.items():
            c = given[year]
            if not isinstance(c, dict) or set(c) != set(_COUNT_KEYS) or not all(
                    isinstance(c[k], int) and not isinstance(c[k], bool) and c[k] >= 0 for k in _COUNT_KEYS):
                errors.append(f"the second_source_check counts of {symbol} {year} are malformed")
                continue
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
    applied_by_digest: dict[str, dict] = {}
    for a in applied:
        if (not isinstance(a, dict) or not all(isinstance(a.get(k), str) for k in (
                "entry_digest", "symbol", "session", "field", "kind", "record_digest",
                "replacement_digest", "final_bar_digest"))
                or not _is_digest_list(a.get("finding_digests"))
                or a["entry_digest"] in applied_by_digest):
            errors.append("the applied list holds a malformed or repeated entry")
            return errors
        applied_by_digest[a["entry_digest"]] = a
    finding_by_digest = {f["digest"]: f for f in findings}
    disposition_entries: dict[str, str] = {}
    for f in findings:
        dispositions = f.get("dispositions")
        if not isinstance(dispositions, list) or len(dispositions) != 1:
            errors.append(f"finding {f['digest']}: it needs exactly 1 disposition")
            continue
        d = dispositions[0]
        if not isinstance(d, dict) or not isinstance(d.get("entry_digest"), str) or not isinstance(d.get("kind"), str):
            errors.append(f"finding {f['digest']}: malformed disposition")
            continue
        disposition_entries[f["digest"]] = d["entry_digest"]
        a = applied_by_digest.get(d["entry_digest"])
        if (a is None or a.get("kind") != d.get("kind")
                or d.get("kind") not in _PERMITTED.get(f.get("reason"), ())
                or f["digest"] not in (a.get("finding_digests") or ())
                or a.get("symbol") != f.get("symbol") or a.get("session") != f.get("session")
                or a.get("field") != f.get("field")):
            errors.append(f"finding {f['digest']}: its disposition does not match an applied entry")
    committed = {entry_digest(r): r for r in resolutions}
    # The accepted corrections give the delivered values of each corrected field, and the
    # check-3 flags of the delivered bars.
    try:
        delivered = _delivered_values(doc.get("corrections"))
        check3, changed = _check_delivered_bars(history, prereg, delivered) if delivered else ({}, set())
    except _MalformedReport as exc:
        errors.append(str(exc))
        return errors

    def is_check3_flag(digest: str, symbol: object, session: object) -> bool:
        return check3.get(digest) == (symbol, session)

    errors.extend(_corrections_errors(doc["corrections"], applied_by_digest, finding_by_digest,
                                      is_check3_flag, committed))
    errors.extend(_visible_check12_errors(doc, findings, changed))
    for a in applied:
        named = list(a.get("finding_digests") or ())
        own = [d for d in named if d in finding_by_digest]
        other = [d for d in named if d not in finding_by_digest]
        # Only 1 shared entry is permitted: a check-3 flag and a measured check-12 finding
        # of the same corrected close (criterion 9).
        if len(own) != 1 or (other and not (a.get("kind") == "correct_fact"
                                            and a.get("field") == "close" and len(other) == 1)):
            errors.append(f"applied entry {a['entry_digest']}: it must clear exactly 1 check-12 finding")
            continue
        # The first finding digest is the finding that the committed entry names (criterion 8).
        if named[0] != a.get("record_digest"):
            errors.append(f"applied entry {a['entry_digest']}: its first finding digest is not "
                          f"the record digest of the entry")
            continue
        # A joined digest is the check-3 flag of the same close, on the delivered bar.
        if other:
            if not is_check3_flag(other[0], a.get("symbol"), a.get("session")):
                errors.append(f"applied entry {a['entry_digest']}: its joined digest is not the "
                              f"check-3 flag of its close")
                continue
        if disposition_entries.get(own[0]) != a["entry_digest"]:
            errors.append(f"applied entry {a['entry_digest']}: its finding names another entry")
        # 7. Each applied entry equals 1 committed entry.
        r = committed.get(a["entry_digest"])
        if (r is None or r.kind != a.get("kind") or r.field != a.get("field")
                or r.record_digest != a.get("record_digest")
                or r.replacement_digest != a.get("replacement_digest")):
            errors.append(f"applied entry {a['entry_digest']}: it differs from the committed entry")
            continue
        # The final bar digest equals the content digest of that bar in the snapshot.
        try:
            bar = history.bar_on(a["symbol"], date.fromisoformat(a["session"]))
        except (KeyError, ValueError, TypeError):
            bar = None
        if bar is None or bar_content_digest([_bar_row(bar)]) != a.get("final_bar_digest"):
            errors.append(f"applied entry {a['entry_digest']}: the final bar digest differs from the snapshot")
    # Each committed check-12 confirmation is in the applied list.
    applied_digests = set(applied_by_digest)
    for digest, r in committed.items():
        if r.kind == "confirm_reported_value" and r.field and digest not in applied_digests:
            errors.append(f"resolution {r.record_digest}: the committed check-12 entry is not applied in the report")
    return errors


class _MalformedReport(GuardError):
    """An accepted report whose content the guard cannot read."""


_PRICE_FIELDS = ("open", "close")


def _index_report_entries(rows: object, name: str) -> dict[str, dict[str, object]]:
    """Validate keys before indexing the supplies or corrections from the report."""
    if not isinstance(rows, list):
        raise _MalformedReport(f"the acceptance report has a malformed {name} list")
    entries: dict[str, dict[str, object]] = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("record_digest"), str):
            raise _MalformedReport(f"the acceptance report has a malformed {name} list")
        entries[row["record_digest"]] = row
    return entries


def _is_digest_list(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(d, str) for d in value)


def _delivered_values(corrections: object) -> dict[tuple[str, str, str], Decimal]:
    """The delivered value of each corrected field, keyed by symbol, day and field: the
    old value of each accepted correction. Each old value must be a finite positive price."""
    if not isinstance(corrections, list):
        raise _MalformedReport("the acceptance report has a malformed corrections list")
    delivered: dict[tuple[str, str, str], Decimal] = {}
    for c in corrections:
        if (not isinstance(c, dict) or not isinstance(c.get("symbol"), str)
                or not isinstance(c.get("day"), str) or c.get("field") not in _PRICE_FIELDS
                or not isinstance(c.get("entry_digest"), str) or not _is_digest_list(c.get("finding_digests"))):
            raise _MalformedReport("the acceptance report has a malformed corrections list")
        key = (c["symbol"], c["day"], c["field"])
        try:
            value = Decimal(str(c.get("old_value")))
        except InvalidOperation:
            value = None
        if value is None or not value.is_finite() or value <= 0:
            raise _MalformedReport(f"correction {c.get('record_digest')}: the old value is not a "
                                   f"finite positive price")
        if key in delivered:
            raise _MalformedReport(f"the acceptance report corrects {' '.join(key)} 2 times")
        delivered[key] = value
    return delivered


def _check_delivered_bars(
    history: History, prereg: Prereg, delivered: dict[tuple[str, str, str], Decimal],
) -> tuple[dict[str, tuple[str, str]], set[tuple[str, str]]]:
    """Restore both delivered prices before computing check-3 flags and identifying
    changed bars. A correction can leave the bar content unchanged."""
    from dataclasses import replace
    from trada.data.quality import large_move_flags
    changed: set[tuple[str, str]] = set()
    flags: dict[str, tuple[str, str]] = {}
    for symbol in history.symbols:
        bars = []
        for b in history.bars_of(symbol):
            day = b.day.isoformat()
            values = {f: delivered[(symbol, day, f)] for f in _PRICE_FIELDS if (symbol, day, f) in delivered}
            restored = replace(b, **values) if values else b
            bars.append(restored)
            if values and bar_content_digest([_bar_row(restored)]) != bar_content_digest([_bar_row(b)]):
                changed.add((symbol, day))
        try:
            issues = large_move_flags(symbol, tuple(bars), history.splits.get(symbol, ()), prereg.quality)
        except ArithmeticError as exc:
            raise _MalformedReport(f"the delivered values of {symbol} cannot be checked: "
                                   f"{type(exc).__name__}") from exc
        for issue in issues:
            flags[issue.record_digest] = (symbol, issue.day.isoformat())
    return flags, changed


def _corrections_errors(corrections: list, applied_by_digest: dict[str, dict],
                        finding_by_digest: dict[str, dict],
                        is_check3_flag: Callable[[str, object, object], bool],
                        committed: dict[str, Resolution]) -> list[str]:
    """The corrections list agrees with the applied list and the findings (criteria 8 and
    9), in both orders of a joined entry. Each correction names its own record digest
    first. Each digest it names is a check-12 finding of the same field or the check-3 flag
    of the same close, at most 1 of each. A correction that names a finding is applied with
    the same entry digest, record digest, field, session and the same finding digests in
    the same order. Each applied correction is in the corrections list. Each correction,
    also one that clears only a check-3 flag and is not applied, equals a committed
    correct_fact entry before it may clear a flag."""
    errors: list[str] = []
    seen: set = set()
    for c in corrections:
        named = c.get("finding_digests")
        where = f"correction {c.get('entry_digest')}"
        r = committed.get(c["entry_digest"])
        if (r is None or r.kind != "correct_fact" or r.record_digest != c.get("record_digest")
                or r.replacement_digest != c.get("replacement_digest") or r.field != c["field"]
                or r.symbol != c["symbol"] or r.session != c["day"]):
            errors.append(f"{where}: it is not a committed correct_fact entry")
            continue
        if not isinstance(named, list) or not named or named[0] != c.get("record_digest"):
            errors.append(f"{where}: its first finding digest is not the record digest of the entry")
            continue
        own = [d for d in named if d in finding_by_digest]
        other = [d for d in named if d not in finding_by_digest]
        if (len(set(named)) != len(named) or len(own) > 1 or len(other) > 1
                or (other and c["field"] != "close")
                or any(finding_by_digest[d].get("field") != c["field"]
                       or finding_by_digest[d].get("symbol") != c["symbol"]
                       or finding_by_digest[d].get("session") != c["day"] for d in own)
                or any(not is_check3_flag(d, c["symbol"], c["day"]) for d in other)):
            errors.append(f"{where}: its finding digests do not match the findings and the check-3 flags")
            continue
        a = applied_by_digest.get(c.get("entry_digest"))
        if not own:
            if a is not None:
                errors.append(f"{where}: it clears no check-12 finding but is applied")
            continue
        seen.add(c.get("entry_digest"))
        if (a is None or a.get("kind") != c.get("kind") or a.get("record_digest") != c.get("record_digest")
                or a.get("field") != c["field"] or a.get("symbol") != c["symbol"]
                or a.get("session") != c["day"] or a.get("finding_digests") != named):
            errors.append(f"{where}: it differs from its applied entry")
    for digest, a in applied_by_digest.items():
        if a.get("kind") == "correct_fact" and digest not in seen:
            errors.append(f"applied entry {digest}: it is not in the corrections list")
    return errors


def _visible_check12_errors(doc: dict, findings: list, corrected: set[tuple[str, str]]) -> list[str]:
    """The check-12 issues in visible_issues agree with the raw findings. On a bar that no
    correction changed, the final rows give the raw finding again: the visible check-12
    issues of those bars equal the raw findings one to one, with digest, symbol, session
    and detail. On a corrected bar the final check gives a digest of the corrected row,
    which the guard cannot recompute: there, at most 1 visible issue for each field."""
    visible = doc.get("visible_issues")
    if (not isinstance(visible, list) or doc.get("visible_count") != len(visible)
            or not all(isinstance(v, dict) and type(v.get("check")) is int for v in visible)):
        return ["the acceptance report has a malformed visible_issues list"]
    shown = [v for v in visible if v["check"] == 12]
    keys = ("record_digest", "symbol", "day", "detail")
    if not all(isinstance(v.get(k), str) for v in shown for k in keys):
        return ["the acceptance report has a malformed visible check-12 issue"]
    raw = Counter((f.get("digest"), f.get("symbol"), f.get("session"), f"{f.get('reason')} {f.get('field')}")
                  for f in findings if (f.get("symbol"), f.get("session")) not in corrected)
    seen = Counter(tuple(v[k] for k in keys) for v in shown if (v["symbol"], v["day"]) not in corrected)
    errors = []
    if seen != raw:
        errors.append("the visible check-12 issues of the unchanged bars differ from the raw findings")
    fields = Counter((v["symbol"], v["day"], v["detail"].rsplit(" ", 1)[-1])
                     for v in shown if (v["symbol"], v["day"]) in corrected)
    if any(n > 1 for n in fields.values()):
        errors.append("a corrected bar has 2 visible check-12 issues for 1 field")
    return errors


def _bar_row(bar) -> dict:
    from trada.data.cache import bar_to_row
    return bar_to_row(bar)


def _quality_errors(history: History, prereg: Prereg, resolutions, research: Path,
                    vendor_hosts: tuple[str, ...] = (), source_url_validator=None,
                    applied_supplies: dict | None = None,
                    applied_corrections: dict | None = None) -> list[str]:
    """The same bounded quality checks as acceptance, including the SHV first session,
    check 11 with the calendar close, and verified confirmations (review 8 / SME 5, 9).
    The shared source_url validator is injected by the real-backtest handler (X1). The
    snapshot already holds the completed split rows and corrected bars (items 17, 20);
    each supply and correction in the resolutions file must match one the acceptance
    report applied, and a corrected bar counts as confirmed for check 3."""
    from trada.data.quality import (run_quality_checks, verify_confirmations,
                                    confirmed_correction_issues, SHV_FIRST_SESSION)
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
        schema8 = prereg.schema == "trada/prereg/8"
        from trada.data.quality import entry_digest
        for res in resolutions:
            if res.kind == "supply_missing_fact":
                listed = (applied_supplies or {}).get(res.record_digest)
                if (listed is None or listed.get("replacement_digest") != res.replacement_digest
                        or (schema8 and listed.get("entry_digest") != entry_digest(res))):
                    errors.append(f"resolution {res.record_digest}: supply_missing_fact was not applied at acceptance")
            elif res.kind == "correct_fact":
                # Schema 8: the digest of the full committed entry, with quotation_sha256,
                # must equal the accepted correction. A changed private file with its new
                # public hash under the same finding fails (criterion 16).
                listed = (applied_corrections or {}).get(res.record_digest)
                if (listed is None or listed.get("replacement_digest") != res.replacement_digest
                        or (schema8 and (listed.get("entry_digest") != entry_digest(res)
                                         or listed.get("field") != res.field))):
                    errors.append(f"resolution {res.record_digest}: correct_fact was not applied at acceptance")
        corrected_bars = [(c["symbol"], date.fromisoformat(c["day"]), c.get("field", "close"))
                          for c in (applied_corrections or {}).values()]
        unresolved = confirmed_correction_issues(report.unresolved(verified), corrected_bars)
        if not report.field_definitions_ok or unresolved:
            errors.append(f"data quality: {[i.detail for i in unresolved]}")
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
            from trada.research.ledger import Ledger
            from trada.clock import SystemClock
            ledger = Ledger(research, SystemClock())
            ok, detail = ledger.verify()
            if not ok:
                errors.append(f"the ledger chain is broken: {detail}")
            records = ledger.records()
            if not records or records[0]["type"] != "genesis":
                errors.append("the ledger has no genesis record")
            else:
                g = records[0]["data"]
                if g.get("registration") != prereg.id or g.get("registration_sha256") != prereg.sha256:
                    errors.append("the ledger identity does not match the registration")
        except Exception as exc:
            errors.append(f"the ledger check failed: {exc}")
    return errors, prereg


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

    # 6. The newest committed vintage entry equals the snapshot, its report and the
    #    ledger vintage_accepted record. The guard reads each file one time (item 5).
    vintage = None
    snapshot_dir = None
    files: tuple[dict, ...] = ()
    acceptance_digest = None
    history = None
    vendor_hosts: tuple[str, ...] = ()
    applied_supplies: dict = {}
    applied_corrections: dict = {}
    try:
        vintages = load_vintages(paths.vintages)
        check_registration_names(prereg, vintages=vintages)
        vintages_sha256 = vintages.sha256
        vintage = vintages.newest
        if vintage is None:
            errors.append("no accepted vintage")
        else:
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
                    report_doc = json.loads(report_path.read_text("utf-8"))
                    if not isinstance(report_doc, dict) or not isinstance(report_doc.get("registration"), dict):
                        raise _MalformedReport("the acceptance report or its registration is malformed")
                    acceptance_digest = hash_canonical(report_doc)
                    hosts = report_doc.get("vendor_hosts", [])
                    if not isinstance(hosts, list) or not all(isinstance(host, str) for host in hosts):
                        raise _MalformedReport("the acceptance report has a malformed vendor host list")
                    vendor_hosts = tuple(hosts)
                    applied_supplies = _index_report_entries(report_doc.get("supplies", []), "supplies")
                    applied_corrections = _index_report_entries(report_doc.get("corrections", []), "corrections")
                    if acceptance_digest != vintage.acceptance_report_digest:
                        errors.append("the acceptance report digest differs from the vintage entry")
                    # L-5: the accepted report must name the approved registration the
                    # run uses, not another registration's vintage.
                    reg = report_doc.get("registration", {})
                    if reg.get("sha256") != prereg.sha256 or reg.get("id") != prereg.id:
                        errors.append("the acceptance report names a different registration")
                    if prereg.schema == "trada/prereg/8":
                        errors.extend(_schema8_report_errors(report_doc, prereg, vintage, _manifest,
                                                             history, resolutions.entries))
    except (GuardError, FileNotFoundError, OSError, PreregError) as exc:
        errors.append(f"vintage check failed: {exc}")

    # 7. The same bounded quality checks as acceptance, before any run_started record.
    if history is not None and vintage is not None:
        errors.extend(_quality_errors(history, prereg, resolutions.entries, research,
                                      vendor_hosts=vendor_hosts,
                                      source_url_validator=source_url_validator,
                                      applied_supplies=applied_supplies,
                                      applied_corrections=applied_corrections))

    # 8. The ledger chain is intact, its identity equals the vintage entry, and the
    #    newest vintage_accepted record matches the vintage snapshot, report and scope.
    try:
        from trada.research.ledger import Ledger
        from trada.clock import SystemClock
        ledger = Ledger(research, SystemClock())
        ok, detail = ledger.verify()
        if not ok:
            errors.append(f"the ledger chain is broken: {detail}")
        if vintage is not None and ledger.identity() != vintage.ledger_identity:
            errors.append("the ledger identity differs from the vintage entry")
        records = ledger.records()
        # L-5: the ledger genesis must name the approved registration used for the run.
        if records and records[0]["type"] == "genesis":
            g = records[0]["data"]
            if g.get("registration_sha256") != prereg.sha256 or g.get("registration") != prereg.id:
                errors.append("the ledger genesis names a different registration")
        if vintage is not None:
            accepted_numbers = [r["data"].get("number") for r in records
                                if r["type"] == "vintage_accepted"]
            if accepted_numbers and max(accepted_numbers) != vintage.number:
                errors.append("the committed newest vintage differs from the newest accepted receipt")
            receipt = next((r for r in records
                            if r["type"] == "vintage_accepted"
                            and r["data"].get("number") == vintage.number), None)
            if receipt is None:
                errors.append("the ledger has no vintage_accepted record for this vintage")
            else:
                data = receipt["data"]
                if (data.get("snapshot_digest") != vintage.snapshot_digest
                        or data.get("acceptance_report_digest") != vintage.acceptance_report_digest
                        or data.get("scope") != vintage.scope):
                    errors.append("the vintage_accepted receipt does not match the vintage snapshot, report and scope")
                # T62: each run starts after the acceptance of its OWN vintage.
                own_starts = [r["seq"] for r in records if r["type"] == "run_started"
                              and r["data"].get("identity", {}).get("vintage") == vintage.number]
                if own_starts and min(own_starts) <= receipt["seq"]:
                    errors.append("a run_started precedes its own vintage_accepted record (T62)")
    except Exception as exc:
        errors.append(f"ledger check failed: {exc}")

    return GuardResult(not errors, tuple(errors), vintage, snapshot_dir, prereg, files,
                       acceptance_digest, resolutions_sha256, evidence_sha256, vintages_sha256,
                       initial_state_digest, history, resolutions.entries, approval, build)