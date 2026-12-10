"""trada_fetch: the only network code (design C.2, Q8, A.11).

An isolated import namespace in the same distribution. Only the handler of
``trada fetch`` imports it, and only when the command runs. It uses urllib.request
and HTTPS only, with an injected opener so tests use a fake. The ``trada`` package
never imports this package.

The order of steps (A.11, coordinator answer Q1): ``fetch bars`` and ``fetch
check`` need commit 2 (the approval), commit 3 (the build authorization) and the
run ledger; they do NOT need a vintage. The owner accepts vintage 1 after fetch
and check (commit 4). Only the real-data backtest run needs an accepted vintage.
"""

from __future__ import annotations

import os
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

from trada_fetch.source import EodhdSource, FakeOpener, SourceError

SEAL_AFTER = date(2011, 2, 1)


def _prerequisites(research: Path, prereg_dir: Path) -> list[str]:
    """A.11 step 5 / Q1: the committed approval (2), the committed reviewed build (3)
    and a ledger whose identity matches the registration. Not a vintage (finding 1).
    R-2: also check the effective execution settings against the committed build."""
    from trada.research.guard import check_fetch_authorization
    from trada.config import SizingConfig, load_limits
    from trada.prereg import load_registration
    import trada
    package_dir = Path(trada.__file__).resolve().parent
    repo = prereg_dir.parent
    prereg = load_registration(prereg_dir / "base-trend-001.toml")
    limits, _ = load_limits(repo / "config" / "limits.toml")
    sizing = SizingConfig(prereg.sizing.headroom, prereg.sizing.rebalance_band,
                          prereg.sizing.min_order_notional_usd, prereg.sizing.share_mode,
                          prereg.sizing.quantity_step)
    return check_fetch_authorization(repo_dir=repo, prereg_dir=prereg_dir,
                                     research_dir=research, package_dir=package_dir,
                                     limits=limits, sizing_config=sizing)


def _dirs() -> tuple[Path, Path, Path]:
    research = Path(os.environ["TRADA_RESEARCH_DIR"])
    prereg = Path(os.environ.get("TRADA_PREREG_DIR", "prereg"))
    cache = Path(os.environ["TRADA_CACHE_DIR"])
    return research, prereg, cache


def _ledger(research: Path):
    from trada.clock import SystemClock
    from trada.research.ledger import Ledger
    return Ledger(research, SystemClock())


def _generation_id(cache: Path, source: str) -> str:
    base = cache / "v1" / source / "generations"
    n = len([p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".staging")]) if base.is_dir() else 0
    return f"g{n + 1}"


def _fetch_bars(source_obj, prereg, cache: Path, research: Path, start: date, end: date) -> int:
    from trada.canonical import hash_canonical
    from trada.data.cache import (GenerationMeta, PinnedReader, read_current, write_generation,
                                  CacheError, bar_to_row, events_to_rows, bar_content_digest,
                                  event_content_digest)
    from trada.data.calendar import load_calendar
    import trada.data
    calendar = load_calendar(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json")
    bars, dividends, splits = {}, {}, {}
    for symbol in prereg.symbols:
        bars[symbol] = source_obj.fetch_bars(symbol, start, end)
        divs, spl = source_obj.fetch_events(symbol, start, end)
        dividends[symbol], splits[symbol] = divs, spl
    # Compare the registered content with the prior generation: additions, removals and
    # revisions of bars and events. A restated volume or adjusted close is not a content
    # revision. A failure to open an existing prior generation is an error, not skipped
    # (finding 15).
    differences: list[dict] = []
    try:
        prev_id = read_current(cache, source_obj.name)
    except CacheError:
        prev_id = None
    if prev_id is not None:
        previous = PinnedReader(cache, source_obj.name, prev_id)
        for symbol in prereg.symbols:
            old_bars = {b.day.isoformat(): bar_content_digest([bar_to_row(b)])
                      for b in previous.bars(symbol)}
            new_bars = {b.day.isoformat(): bar_content_digest([bar_to_row(b)])
                      for b in bars[symbol]}
            for day in sorted(set(old_bars) | set(new_bars)):
                if day not in old_bars:
                    differences.append({"symbol": symbol, "date": day, "change": "added"})
                elif day not in new_bars:
                    differences.append({"symbol": symbol, "date": day, "change": "removed"})
                elif old_bars[day] != new_bars[day]:
                    differences.append({"symbol": symbol, "date": day, "change": "revised"})
            od, osp, ot = previous.events(symbol)
            old_ev = {(r["kind"], r["ex_date"]): event_content_digest([r])
                      for r in events_to_rows(od, osp, ot)}
            new_ev = {(r["kind"], r["ex_date"]): event_content_digest([r])
                      for r in events_to_rows(dividends[symbol], splits[symbol], ())}
            for key in sorted(set(old_ev) | set(new_ev)):
                day = key[1]
                if key not in old_ev:
                    differences.append({"symbol": symbol, "date": day, "change": "added", "kind": key[0]})
                elif key not in new_ev:
                    differences.append({"symbol": symbol, "date": day, "change": "removed", "kind": key[0]})
                elif old_ev[key] != new_ev[key]:
                    differences.append({"symbol": symbol, "date": day, "change": "revised", "kind": key[0]})
    meta = GenerationMeta(source_obj.name, prereg.data_plan, "2026-12-08",
                          datetime.now(timezone.utc).isoformat(), end.isoformat(),
                          calendar.name, calendar.version, calendar.sha256)
    gen_id = _generation_id(cache, source_obj.name)
    manifest = write_generation(cache, gen_id, meta, bars=bars, dividends=dividends, splits=splits)
    visible = [d for d in differences if d["date"] <= SEAL_AFTER.isoformat()]
    sealed = [d for d in differences if d["date"] > SEAL_AFTER.isoformat()]
    sealed_digest = hash_canonical(sealed)
    ledger = _ledger(research)
    ledger.append("fetch", {"generation_id": gen_id, "generation_digest": manifest["generation_digest"],
                            "visible_differences": visible, "sealed_digest": sealed_digest})
    # The same sealed receipt for zero and nonzero later revisions: it does not disclose
    # whether a later revision exists (finding 15 / SME 7).
    sealed_dir = research / "sealed"
    sealed_dir.mkdir(parents=True, exist_ok=True)
    (sealed_dir / f"{gen_id}.json").write_text(__import__("json").dumps(sealed), encoding="utf-8")
    ledger.append("sealed_detail", {"digest": sealed_digest, "generation_id": gen_id})
    print(f"fetch bars: generation {gen_id} written")
    for d in visible:
        print(f"  revised earlier row {d['symbol']} {d['date']}")
    print(f"later sessions: sealed {sealed_digest}")
    return 0


def _fetch_check(prereg, cache: Path, research: Path) -> int:
    from trada.canonical import canonical_dumps, hash_canonical
    from trada.data.cache import PinnedReader, read_current
    from trada.data.bars import History
    from trada.data.calendar import load_calendar
    from trada.data.quality import run_quality_checks
    from trada.prereg import load_resolutions
    from trada_fetch.acceptance import FieldDoc, blocking_issues, _visible_report, verify_field_definitions
    from trada_fetch.field_evidence import verify_field_evidence, FieldEvidenceError
    import trada.data
    import json
    calendar = load_calendar(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json")
    gen_id = read_current(cache, prereg.data_source)
    reader = PinnedReader(cache, prereg.data_source, gen_id)
    gen_digest = reader.manifest["generation_digest"]
    bars = {s: reader.bars(s) for s in reader.symbols()}
    dividends, splits, terminations = {}, {}, {}
    for s in reader.symbols():
        d, sp, t = reader.events(s)
        dividends[s], splits[s] = d, sp
        if t:
            terminations[s] = t[0]
    start = min((b[0].day for b in bars.values() if b), default=calendar.start)
    end = max((b[-1].day for b in bars.values() if b), default=calendar.end)
    history = History(calendar=calendar, start=start, bars=bars, dividends=dividends,
                      splits=splits, terminations=terminations)
    acceptance_dir = research / "acceptance"
    acceptance_dir.mkdir(parents=True, exist_ok=True)
    # Dated vendor field-definition evidence, never the fee schedule (finding 2 / SME 2).
    evidence_path = os.environ.get("TRADA_FIELD_EVIDENCE")
    if not evidence_path:
        print("refused: TRADA_FIELD_EVIDENCE is required (dated vendor field documentation)")
        return 64
    try:
        evidence = json.loads(Path(evidence_path).read_text("utf-8"))
        verify_field_evidence(evidence, prereg.field_definitions,
                              fee_sha256=prereg.fees.document_sha256,
                              fee_address=prereg.raw["fees"]["schedule"],
                              history_start=prereg.history_start.isoformat(),
                              history_end=prereg.history_end.isoformat(),
                              acceptance_dir=acceptance_dir)
    except (FieldEvidenceError, OSError, ValueError) as exc:
        print(f"refused: field evidence: {exc}")
        return 64
    fd = prereg.field_definitions
    doc = FieldDoc(fd["open"], fd["close"], fd["close_accepted_forms"][0], fd["volume"],
                   hash_canonical(evidence), evidence.get("retrieved_on", "2026-12-08"))
    try:
        verify_field_definitions(doc, fd)
    except Exception as exc:
        print(f"refused: field definitions: {exc}")
        return 64
    # The registered span and instruments, not the observed rows (finding 2 / SME 2).
    report = run_quality_checks(history, prereg.quality, required_start=prereg.history_start,
                                required_end=prereg.history_end, required_symbols=prereg.symbols)
    prereg_dir = Path(os.environ.get("TRADA_PREREG_DIR", "prereg"))
    resolutions = load_resolutions(prereg_dir / "base-trend-001.resolutions.toml").entries
    blocking = blocking_issues(report, resolutions, SEAL_AFTER)
    if not report.field_definitions_ok or blocking:
        # Any visible error or unresolved flag fails the check: no passing report, no snapshot.
        print(f"refused: acceptance: {len(blocking)} unresolved visible issue(s)")
        for i in blocking[:10]:
            print(f"  {i.symbol} {i.day} {i.detail}")
        return 64
    sealed = [i.to_data() for i in report.issues if i.day is not None and i.day > SEAL_AFTER]
    visible_report = _visible_report(report, doc, sealed, SEAL_AFTER)
    visible_report["generation_id"] = gen_id
    visible_report["generation_digest"] = gen_digest
    visible_report["passing"] = True
    (acceptance_dir / "current").mkdir(parents=True, exist_ok=True)
    (acceptance_dir / "current" / "report.json").write_text(canonical_dumps(visible_report), encoding="utf-8")
    ledger = _ledger(research)
    ledger.append("acceptance_report", {"digest": hash_canonical(visible_report),
                                        "generation_id": gen_id, "generation_digest": gen_digest,
                                        "passing": True})
    if sealed:
        sealed_dir = research / "sealed"
        sealed_dir.mkdir(parents=True, exist_ok=True)
        digest = visible_report["sealed_digest"]
        (sealed_dir / f"acceptance-{digest.split(':')[-1][:12]}.json").write_text(
            canonical_dumps(sealed), encoding="utf-8")
        ledger.append("sealed_detail", {"digest": digest})
    print(f"fetch check: acceptance report written ({visible_report['visible_count']} visible issues)")
    print("later sessions: sealed " + visible_report["sealed_digest"])
    return 0


def _fetch_snapshot(prereg, cache: Path, research: Path) -> int:
    """The owner's acceptance act (A.11 step 7, finding 3 / SME 6). It refuses unless a
    passing acceptance report exists for the current generation digest. It builds the
    read-only train-1 snapshot ``snapshots/vintage-N`` (rows up to 2011-02-01 only),
    copies the report to ``acceptance/vintage-N``, records ``vintage_accepted`` and prints
    the exact ``vintages.toml`` entry the owner commits (commit 4)."""
    from trada.canonical import canonical_dumps, hash_canonical
    from trada.data.cache import (PinnedReader, read_current, BAR_COLUMNS, EVENT_COLUMNS,
                                  bar_to_row, events_to_rows, _csv_bytes, _file_entry,
                                  generation_digest, CACHE_SCHEMA)
    from trada.data.calendar import load_calendar
    import trada.data
    import json
    calendar = load_calendar(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json")
    gen_id = read_current(cache, prereg.data_source)
    reader = PinnedReader(cache, prereg.data_source, gen_id)
    gen_digest = reader.manifest["generation_digest"]
    report_path = research / "acceptance" / "current" / "report.json"
    if not report_path.is_file():
        print("refused: no acceptance report; run fetch check first")
        return 64
    report = json.loads(report_path.read_text("utf-8"))
    if not report.get("passing") or report.get("generation_digest") != gen_digest:
        print("refused: no passing acceptance report for the current generation digest")
        return 64
    ledger = _ledger(research)
    records = ledger.records()
    frozen = any(r["type"] == "runner_frozen" for r in records)
    # Before runner_frozen the scope is always train-1; PR B has no promotion (trada-0005).
    scope = "train-1"
    cutoff = SEAL_AFTER
    accepted = [r["data"]["number"] for r in records if r["type"] == "vintage_accepted"]
    number = (max(accepted) + 1) if accepted else 1
    predecessor = number - 1
    snap = research / "snapshots" / f"vintage-{number}"
    if snap.exists():
        print(f"refused: snapshot vintage-{number} already exists")
        return 64
    (snap / "bars").mkdir(parents=True)
    (snap / "events").mkdir(parents=True)
    files: list[dict] = []
    cutoff_text = cutoff.isoformat()
    # Apply valid factual corrections (Q-A): the replacement event row takes the place
    # of the vendor row it names. A correction needs independent issuer evidence (not
    # "vendor"), a matching replacement digest, and a valid entry; otherwise no effect.
    from trada.data.cache import event_content_digest
    from trada.prereg import load_resolutions
    prereg_dir = Path(os.environ.get("TRADA_PREREG_DIR", "prereg"))
    resolutions = load_resolutions(prereg_dir / "base-trend-001.resolutions.toml").entries
    replacements: dict[str, tuple[dict, str]] = {}
    for res in resolutions:
        if res.valid() and res.replacement and res.independent_source != "vendor":
            row = dict(res.replacement)
            if event_content_digest([row]) == res.replacement_digest:
                replacements[res.record_digest] = (row, res.replacement_digest)
    applied: list[dict] = []
    for symbol in reader.symbols():
        bars = tuple(b for b in reader.bars(symbol) if b.day <= cutoff)
        rows = [bar_to_row(b) for b in bars]
        raw = _csv_bytes(BAR_COLUMNS, rows)
        (snap / "bars" / f"{symbol}.csv").write_bytes(raw)
        files.append(_file_entry(symbol, "bars", rows, raw, BAR_COLUMNS))
        d, sp, t = reader.events(symbol)
        ev_rows = []
        for r in events_to_rows(d, sp, t):
            digest = event_content_digest([r])
            if digest in replacements:
                row, rdigest = replacements[digest]
                ev_rows.append(row)
                applied.append({"record_digest": digest, "replacement_digest": rdigest,
                                "symbol": symbol, "kind": row.get("kind", "")})
            else:
                ev_rows.append(r)
        ev_rows = [r for r in ev_rows if r["ex_date"] <= cutoff_text]
        raw = _csv_bytes(EVENT_COLUMNS, ev_rows)
        (snap / "events" / f"{symbol}.csv").write_bytes(raw)
        files.append(_file_entry(symbol, "events", ev_rows, raw, EVENT_COLUMNS))
    manifest = {"schema": CACHE_SCHEMA, "source": prereg.data_source, "plan": prereg.data_plan,
                "terms_version": reader.manifest["terms_version"],
                "retrieval_time": reader.manifest["retrieval_time"],
                "cutoff_session": cutoff_text, "scope": scope,
                "calendar_name": calendar.name, "calendar_version": calendar.version,
                "calendar_sha256": calendar.sha256, "generation_id": f"vintage-{number}",
                "resolutions_applied": applied,
                "files": files}
    manifest["generation_digest"] = generation_digest(manifest)
    (snap / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=1), encoding="utf-8")
    shutil.copy(Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json",
                snap / "calendar.json")
    acc_dir = research / "acceptance" / f"vintage-{number}"
    acc_dir.mkdir(parents=True, exist_ok=True)
    acc_report = {**report, "scope": scope, "vintage": number}
    (acc_dir / "report.json").write_text(canonical_dumps(acc_report), encoding="utf-8")
    acc_digest = hash_canonical(acc_report)
    snap_digest = hash_canonical({"generation_digest": manifest["generation_digest"],
                                  "calendar_sha256": calendar.sha256})
    for path in snap.rglob("*"):
        if path.is_file():
            path.chmod(0o444)
    ledger.append("vintage_accepted", {"number": number, "snapshot_digest": snap_digest,
                                       "acceptance_report_digest": acc_digest, "scope": scope})
    print(f"fetch snapshot: vintage-{number} accepted (scope {scope}, read-only, rows <= {cutoff_text})")
    print("the owner commits this entry as prereg/base-trend-001.vintages.toml (commit 4):")
    print("[[entry]]")
    print(f"number = {number}")
    print(f'snapshot_digest = "{snap_digest}"')
    print(f'source = "{prereg.data_source}"')
    print(f'plan = "{prereg.data_plan}"')
    print(f'schema = "{CACHE_SCHEMA}"')
    print(f'retrieval_time = "{reader.manifest["retrieval_time"]}"')
    print(f'calendar_hash = "{calendar.sha256}"')
    print(f'scope = "{scope}"')
    print(f'ledger_identity = "{ledger.identity()}"')
    print(f'acceptance_report_digest = "{acc_digest}"')
    print('accepted_by = "<owner>"')
    print('accepted_on = "<YYYY-MM-DD>"')
    print('reason = "<owner reason>"')
    print(f"predecessor = {predecessor}")
    return 0


def main(command: str, *, source: str = "eodhd", opener=None, source_obj=None,
         start: date | None = None, end: date | None = None) -> int:
    if not os.environ.get("TRADA_RESEARCH_DIR"):
        print("refused: TRADA_RESEARCH_DIR is required")
        return 64
    if not os.environ.get("TRADA_CACHE_DIR"):
        print("refused: TRADA_CACHE_DIR is required")
        return 64
    research, prereg_dir, cache = _dirs()
    missing = _prerequisites(research, prereg_dir)
    if missing:
        for item in missing:
            print(f"refused: {item}")
        return 64
    from trada.prereg import load_registration
    prereg = load_registration(prereg_dir / "base-trend-001.toml")
    if source_obj is None:
        if source != "eodhd":
            print(f"refused: unknown source {source!r}")
            return 64
        source_obj = EodhdSource(opener)
    try:
        if command == "bars":
            return _fetch_bars(source_obj, prereg, cache, research,
                               start or prereg.history_start, end or prereg.history_end)
        if command == "check":
            return _fetch_check(prereg, cache, research)
        if command == "snapshot":
            return _fetch_snapshot(prereg, cache, research)
    except SourceError as exc:
        print(f"refused: {exc}")
        return 64
    print(f"refused: unknown fetch command {command!r}")
    return 64
