"""trada_fetch: the only network code (design C.2, Q8, A.11, addendum items 4, 6, 11).

An isolated import namespace in the same distribution. Only the handler of
``trada fetch`` imports it, and only when the command runs. It uses urllib.request
and HTTPS only, with an injected opener so tests use a fake. The ``trada`` package
never imports this package.

The simplified data path (owner decision 2026-12-10):
- ``fetch bars`` writes one generation. Training rows (sessions up to 2011-02-01) are
  validated; later rows are kept raw and unread. There is no revision comparison.
- ``fetch check`` runs the quality checks on the bounded train-1 rows as a preview and
  accepts nothing.
- ``fetch snapshot`` runs the same checks in the same process and writes the snapshot,
  the acceptance report and the ledger ``vintage_accepted`` record only when every check
  passes. Acceptance never depends on an earlier report file. It prints the
  ``vintages.toml`` entry the owner commits (commit 4).
"""

from __future__ import annotations

import os
import shutil
from datetime import date, datetime, timezone
from pathlib import Path

from trada_fetch.source import EodhdSource, FakeOpener, SourceError, adapter_hosts

SEAL_AFTER = date(2011, 2, 1)


def _prerequisites(research: Path, prereg_dir: Path, registration_id: str,
                   config_path: str | None = None) -> tuple[list[str], object]:
    """A.11 step 5: the approval (commit 2), the reviewed build (commit 3) and a ledger
    whose genesis matches the registration. Not a vintage. The registration, evidence
    and initial resolutions hashes must equal the approval, and the running build and
    effective settings must equal the newest build entry (item 12, review 7 / SME 11).
    The effective settings come from the operative config (the selected --config), not
    the registration. A missing [sizing] table is refused, not defaulted (ruling L-9).
    Return (errors, approved registration); fetch uses that object, never reopens (X4)."""
    from trada.research.guard import check_fetch_authorization
    from trada.config import load_config, load_limits, resolve_config_path
    import trada
    package_dir = Path(trada.__file__).resolve().parent
    try:
        # One config lookup rule for init, preview, snapshot and run (L-9, SME 5).
        config = load_config(resolve_config_path(config_path, prereg_dir.parent))
        limits, _ = load_limits(config.limits_path)
        sizing = config.sizing
    except Exception as exc:
        return [f"the operative config or registration is missing or invalid: {exc}"], None
    if sizing is None:
        return ["the operative config has no [sizing] table; the registered sizing is required"], None
    return check_fetch_authorization(prereg_dir=prereg_dir, research_dir=research,
                                     package_dir=package_dir, registration_id=registration_id,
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


def _calendar_path() -> Path:
    import trada.data
    return Path(trada.data.__file__).resolve().parent / "calendars" / "xnys-v1.json"


def _fetch_bars(source_obj, prereg, cache: Path, research: Path, start: date, end: date) -> int:
    from trada.data.cache import GenerationMeta, write_generation
    from trada.data.calendar import load_calendar
    from trada.data.quality import SHV_INCEPTION
    calendar = load_calendar(_calendar_path())
    bars, dividends, splits = {}, {}, {}
    symbols = tuple(prereg.symbols)
    if prereg.risk_free_proxy and prereg.risk_free_proxy not in symbols:
        symbols = symbols + (prereg.risk_free_proxy,)
    for symbol in symbols:
        # Request SHV from its fund inception 2007-01-05; the required coverage starts at
        # its first trading session 2007-01-11 (item 16). The traded funds start at the
        # registered start. The adapter keeps later rows raw and unread.
        sym_start = SHV_INCEPTION if symbol == prereg.risk_free_proxy else start
        fetched = source_obj.fetch_bars(symbol, sym_start, end)
        bars[symbol] = tuple(b for b in fetched if b.day <= SEAL_AFTER)
        divs, spl = source_obj.fetch_events(symbol, sym_start, end)
        dividends[symbol] = tuple(d for d in divs if d.ex_date <= SEAL_AFTER)
        splits[symbol] = tuple(s for s in spl if s.ex_date <= SEAL_AFTER)
    later = getattr(source_obj, "later", {})
    meta = GenerationMeta(source_obj.name, prereg.data_plan, "2026-12-08",
                          datetime.now(timezone.utc).isoformat(), SEAL_AFTER.isoformat(),
                          calendar.name, calendar.version, calendar.sha256)
    gen_id = _generation_id(cache, source_obj.name)
    manifest = write_generation(cache, gen_id, meta, bars=bars, dividends=dividends,
                                splits=splits, later=later)
    ledger = _ledger(research)
    ledger.append("fetch", {"generation_id": gen_id, "generation_digest": manifest["generation_digest"]})
    print(f"fetch bars: generation {gen_id} written")
    return 0


def _check_generation(prereg, prereg_dir: Path, cache: Path, research: Path) -> dict:
    """Run every quality check on exactly the bounded train-1 rows (item 4). Shared by
    the preview check and the snapshot so both judge the same rows the same way. Returns
    a result dict; ``ok`` is true only when every check passes."""
    from trada.data.cache import PinnedReader, read_current
    from trada.data.bars import History
    from trada.data.calendar import load_calendar
    from trada.data.quality import (run_quality_checks, verify_confirmations,
                                    verify_supplied_notices, apply_supplies,
                                    verify_correct_facts, apply_corrections,
                                    confirmed_correction_issues, SHV_FIRST_SESSION)
    from trada.prereg import load_resolutions, registration_paths
    from trada_fetch.field_evidence import verify_field_evidence, FieldEvidenceError
    from trada_fetch.source_url import validate_source_url
    import json
    calendar = load_calendar(_calendar_path())
    gen_id = read_current(cache, prereg.data_source)
    # A legacy mixed generation carries the requested delivery end as its cutoff and
    # mixes later rows into the market files. The real path cannot isolate its training
    # prefix, so it is refused before any market row is read (review 7 / SME 6). The
    # current writer bounds the files at 2011-02-01 and keeps later rows separate.
    manifest_path = cache / "v1" / prereg.data_source / "generations" / gen_id / "manifest.json"
    try:
        cutoff_text = json.loads(manifest_path.read_text("utf-8")).get("cutoff_session")
        legacy = cutoff_text is None or date.fromisoformat(cutoff_text) > SEAL_AFTER
    except (OSError, ValueError):
        legacy = True
    if legacy:
        return {"ok": False, "blocking": (),
                "messages": [f"generation {gen_id} is a legacy mixed generation; fetch a new generation"]}
    reader = PinnedReader(cache, prereg.data_source, gen_id)
    gen_digest = reader.manifest["generation_digest"]
    cutoff = SEAL_AFTER
    acceptance_dir = research / "acceptance"
    result: dict = {"ok": False, "messages": [], "blocking": (), "gen_id": gen_id,
                    "gen_digest": gen_digest, "reader": reader, "calendar": calendar,
                    "cutoff": cutoff}
    # Dated vendor field-definition evidence, never the fee schedule (item 8). A
    # malformed evidence file fails cleanly here (review 3).
    evidence_path = os.environ.get("TRADA_FIELD_EVIDENCE")
    if not evidence_path:
        result["messages"].append("TRADA_FIELD_EVIDENCE is required (dated vendor field documentation)")
        return result
    try:
        evidence = json.loads(Path(evidence_path).read_text("utf-8"))
        close_form = verify_field_evidence(evidence, prereg.field_definitions,
                                           fee_sha256=prereg.fees.document_sha256,
                                           fee_address=prereg.raw["fees"]["schedule"],
                                           history_start=prereg.history_start.isoformat(),
                                           history_end=prereg.history_end.isoformat(),
                                           acceptance_dir=acceptance_dir)
    except (FieldEvidenceError, OSError, ValueError) as exc:
        result["messages"].append(f"field evidence: {exc}")
        return result
    resolutions = load_resolutions(registration_paths(prereg_dir, prereg.id).resolutions,
                                   registration_schema=prereg.schema).entries
    # The bounded train-1 rows the snapshot will hold (<= cutoff). Later rows stay in
    # the cache unread; they never enter this History (items 4, 11).
    bars = {s: tuple(b for b in reader.bars(s) if b.day <= cutoff) for s in reader.symbols()}
    dividends, splits, terminations = {}, {}, {}
    for s in reader.symbols():
        d, sp, t = reader.events(s)
        dividends[s] = tuple(x for x in d if x.ex_date <= cutoff)
        splits[s] = tuple(x for x in sp if x.ex_date <= cutoff)
        # A later termination is a later row: it never enters the training History (L-7).
        tt = tuple(x for x in t if x.day <= cutoff)
        if tt:
            terminations[s] = tt[0]
    start = min((b[0].day for b in bars.values() if b), default=calendar.start)
    history = History(calendar=calendar, start=start, bars=bars, dividends=dividends,
                      splits=splits, terminations=terminations)
    required_symbols = tuple(prereg.symbols)
    symbol_starts: dict = {}
    shv = prereg.risk_free_proxy
    if shv:
        if shv not in required_symbols:
            required_symbols = required_symbols + (shv,)
        # Required SHV coverage starts at its first trading session, not the inception
        # (item 16). The fetch still requests from the inception.
        symbol_starts[shv] = SHV_FIRST_SESSION
    report = run_quality_checks(history, prereg.quality, required_start=prereg.history_start,
                                required_end=cutoff, required_symbols=required_symbols,
                                symbol_starts=symbol_starts, notice_check=True)
    verified, conf_errors = verify_confirmations(resolutions, report, history,
                                                 acceptance_dir, cutoff=cutoff,
                                                 vendor_hosts=adapter_hosts(prereg.data_source),
                                                 fee_sha256=prereg.fees.document_sha256,
                                                 source_url_validator=validate_source_url)
    supplies, supply_errors = verify_supplied_notices(resolutions, report, history,
                                                      acceptance_dir, cutoff=cutoff,
                                                      vendor_hosts=adapter_hosts(prereg.data_source),
                                                      fee_sha256=prereg.fees.document_sha256,
                                                      source_url_validator=validate_source_url)
    corrections, corr_errors = verify_correct_facts(resolutions, report, history,
                                                    acceptance_dir, cutoff=cutoff,
                                                    vendor_hosts=adapter_hosts(prereg.data_source),
                                                    fee_sha256=prereg.fees.document_sha256,
                                                    source_url_validator=validate_source_url)
    # Apply the verified notices and corrections in this same process and re-run every
    # check on the corrected rows (items 17, 20). Check 11 judges the completed split row
    # (A.8); the corrected bar counts as confirmed for check 3.
    completed = apply_supplies(history, supplies)
    completed = apply_corrections(completed, corrections)
    if supplies or corrections:
        report = run_quality_checks(completed, prereg.quality, required_start=prereg.history_start,
                                    required_end=cutoff, required_symbols=required_symbols,
                                    symbol_starts=symbol_starts, notice_check=True)
    unresolved = confirmed_correction_issues(report.unresolved(verified),
                                             [(sym, day) for _res, sym, day, *_ in corrections])
    result.update({"history": completed, "report": report, "verified": verified,
                   "supplies": supplies, "corrections": corrections,
                   "evidence": evidence, "close_form": close_form})
    result["messages"].extend(conf_errors)
    result["messages"].extend(supply_errors)
    result["messages"].extend(corr_errors)
    if not report.field_definitions_ok or unresolved:
        result["messages"].append(f"acceptance: {len(unresolved)} unresolved visible issue(s)")
        result["blocking"] = unresolved
    result["ok"] = not result["messages"]
    return result


def _unchanged_record_digest(issue, history) -> str:
    """The content digest of the unchanged record behind a blocking issue (item 18), so
    the owner can prepare a resolution. A missing bar or a missing history has no record;
    it prints ``-``. No price or return is printed."""
    from trada.data.cache import bar_to_row, bar_content_digest, event_content_digest, events_to_rows
    inputs = issue.inputs or {}
    if "event" in inputs:
        return event_content_digest([inputs["event"]])
    if history is None or issue.day is None:
        return "-"
    if issue.check in (4, 5, 11):
        for sp in history.splits.get(issue.symbol, ()):
            if sp.ex_date == issue.day:
                return event_content_digest(events_to_rows((), (sp,), ()))
        for div in history.dividends.get(issue.symbol, ()):
            if div.ex_date == issue.day:
                return event_content_digest(events_to_rows((div,), (), ()))
        term = history.terminations.get(issue.symbol)
        if term is not None and term.day == issue.day:
            return event_content_digest(events_to_rows((), (), (term,)))
        return "-"
    bar = history.bar_on(issue.symbol, issue.day)
    if bar is not None:
        return bar_content_digest([bar_to_row(bar)])
    return "-"


def _print_refusal(res: dict) -> None:
    for m in res["messages"]:
        print(f"refused: {m}")
    # The printed detail holds no price or return (C.2): symbol, session, check, the
    # affected-record digest and the digest of the unchanged record (item 18).
    history = res.get("history")
    for i in res["blocking"]:
        unchanged = _unchanged_record_digest(i, history)
        print(f"  {i.symbol} {i.day} check {i.check} record {i.record_digest} unchanged {unchanged}")


def _fetch_check(prereg, prereg_dir: Path, cache: Path, research: Path) -> int:
    """A preview: run the same checks as the snapshot and accept nothing (item 4)."""
    res = _check_generation(prereg, prereg_dir, cache, research)
    if not res["ok"]:
        _print_refusal(res)
        return 64
    print(f"fetch check: preview passes ({len(res['report'].issues)} visible issue(s)); accepts nothing")
    return 0


def _remove_tree(path: Path) -> None:
    """Remove a tree that may hold read-only files (orphan snapshot recovery)."""
    for p in path.rglob("*"):
        if p.is_file():
            p.chmod(0o644)
    shutil.rmtree(path, ignore_errors=True)


def _fetch_snapshot(prereg, prereg_dir: Path, cache: Path, research: Path) -> int:
    """The owner's acceptance act (A.11 step 7, item 4). It runs every check on exactly
    the bounded train-1 rows in this same process and writes the snapshot, the report
    beside it and the ledger ``vintage_accepted`` record only when every check passes.
    It stages privately and publishes with one atomic rename so an interrupted attempt
    can be retried. It prints the exact ``vintages.toml`` entry the owner commits."""
    from trada.canonical import canonical_dumps, hash_canonical
    from trada.data.cache import (BAR_COLUMNS, EVENT_COLUMNS, bar_to_row, events_to_rows,
                                  _csv_bytes, _file_entry, generation_digest, CACHE_SCHEMA)
    from trada.prereg import load_build, registration_paths
    from trada_fetch.acceptance import build_acceptance_report
    import json
    import fcntl
    import uuid
    res = _check_generation(prereg, prereg_dir, cache, research)
    if not res["ok"]:
        _print_refusal(res)
        return 64
    reader, calendar, cutoff = res["reader"], res["calendar"], res["cutoff"]
    report, verified = res["report"], res["verified"]
    supplies = res["supplies"]
    corrections = res["corrections"]
    evidence, close_form, gen_id = res["evidence"], res["close_form"], res["gen_id"]
    paths = registration_paths(prereg_dir, prereg.id)
    build = load_build(paths.build)
    ledger = _ledger(research)
    scope = "train-1"
    cutoff_text = cutoff.isoformat()
    snapshots_dir = research / "snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    lock_path = snapshots_dir / ".allocate.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        records = ledger.records()
        accepted = [r["data"]["number"] for r in records if r["type"] == "vintage_accepted"]
        number = (max(accepted) + 1) if accepted else 1
        predecessor = number - 1
        snap = snapshots_dir / f"vintage-{number}"
        has_receipt = any(r["type"] == "vintage_accepted" and r["data"].get("number") == number
                          for r in records)
        if snap.exists():
            if has_receipt:
                print(f"refused: snapshot vintage-{number} already exists")
                return 64
            _remove_tree(snap)  # an interrupted publication left no receipt: recover
        staging = snapshots_dir / f".staging-{uuid.uuid4().hex}"
        (staging / "bars").mkdir(parents=True)
        (staging / "events").mkdir(parents=True)
        files: list[dict] = []
        try:
            for symbol in reader.symbols():
                hist = res["history"]
                bars = tuple(b for b in hist.bars_of(symbol) if b.day <= cutoff)
                rows = [bar_to_row(b) for b in bars]
                raw = _csv_bytes(BAR_COLUMNS, rows)
                (staging / "bars" / f"{symbol}.csv").write_bytes(raw)
                files.append(_file_entry(symbol, "bars", rows, raw, BAR_COLUMNS))
                # Store the completed event rows: a verified split notice is filled in
                # (item 17). The guarded run reads only these snapshot rows.
                d = hist.dividends.get(symbol, ())
                sp = hist.splits.get(symbol, ())
                ev_rows = events_to_rows(tuple(x for x in d if x.ex_date <= cutoff),
                                         tuple(x for x in sp if x.ex_date <= cutoff), ())
                raw = _csv_bytes(EVENT_COLUMNS, ev_rows)
                (staging / "events" / f"{symbol}.csv").write_bytes(raw)
                files.append(_file_entry(symbol, "events", ev_rows, raw, EVENT_COLUMNS))
            manifest = {"schema": CACHE_SCHEMA, "source": prereg.data_source, "plan": prereg.data_plan,
                        "terms_version": reader.manifest["terms_version"],
                        "retrieval_time": reader.manifest["retrieval_time"],
                        "cutoff_session": cutoff_text, "scope": scope,
                        "calendar_name": calendar.name, "calendar_version": calendar.version,
                        "calendar_sha256": calendar.sha256, "generation_id": f"vintage-{number}",
                        "files": files}
            manifest["generation_digest"] = generation_digest(manifest)
            (staging / "manifest.json").write_text(json.dumps(manifest, sort_keys=True, indent=1), encoding="utf-8")
            shutil.copy(_calendar_path(), staging / "calendar.json")
            snap_digest = hash_canonical({"generation_digest": manifest["generation_digest"],
                                          "calendar_sha256": calendar.sha256})
            acc_report = build_acceptance_report(report, snapshot_digest=snap_digest,
                                                 generation_id=gen_id, prereg=prereg, build=build,
                                                 evidence=evidence, close_form=close_form,
                                                 confirmations=verified, supplies=supplies,
                                                 corrections=corrections, scope=scope, vintage=number)
            (staging / "report.json").write_text(canonical_dumps(acc_report), encoding="utf-8")
            acc_digest = hash_canonical(acc_report)
            for path in staging.rglob("*"):
                if path.is_file():
                    path.chmod(0o444)
            os.rename(staging, snap)
        except BaseException:
            _remove_tree(staging)
            raise
        ledger.append("vintage_accepted", {"number": number, "snapshot_digest": snap_digest,
                                           "acceptance_report_digest": acc_digest, "scope": scope})
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    print(f"fetch snapshot: vintage-{number} accepted (scope {scope}, read-only, rows <= {cutoff_text})")
    print(f"the owner commits this entry as prereg/{paths.vintages.name} (commit 4):")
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
         start: date | None = None, end: date | None = None, config_path: str | None = None,
         registration: str | None = None) -> int:
    # The registration id selects the 6 registration files. It comes from --registration
    # or TRADA_REGISTRATION; the code has no default id (draft 3.2).
    registration = registration or os.environ.get("TRADA_REGISTRATION")
    if not registration:
        print("refused: the registration id is required (--registration or TRADA_REGISTRATION)")
        return 64
    if not os.environ.get("TRADA_RESEARCH_DIR"):
        print("refused: TRADA_RESEARCH_DIR is required")
        return 64
    if not os.environ.get("TRADA_CACHE_DIR"):
        print("refused: TRADA_CACHE_DIR is required")
        return 64
    research, prereg_dir, cache = _dirs()
    missing, prereg = _prerequisites(research, prereg_dir, registration, config_path)
    if missing:
        for item in missing:
            print(f"refused: {item}")
        return 64
    # Use the approved registration object the authorization step returned; never reopen
    # the file, so a concurrent replacement cannot change the bytes fetch uses (X4).
    if source_obj is None:
        if source != "eodhd":
            print(f"refused: unknown source {source!r}")
            return 64
        # The real fetch needs the paid-plan credential before any request (E1). The
        # message names the variable, never a key or a URL. An injected test source does
        # not use the network, so it does not need the credential.
        if command == "bars" and not os.environ.get("EODHD_API_TOKEN"):
            print("refused: EODHD_API_TOKEN is required for fetch bars")
            return 64
        source_obj = EodhdSource(opener)
    try:
        if command == "bars":
            return _fetch_bars(source_obj, prereg, cache, research,
                               start or prereg.history_start, end or prereg.history_end)
        if command == "check":
            return _fetch_check(prereg, prereg_dir, cache, research)
        if command == "snapshot":
            return _fetch_snapshot(prereg, prereg_dir, cache, research)
    except SourceError as exc:
        print(f"refused: {exc}")
        return 64
    print(f"refused: unknown fetch command {command!r}")
    return 64