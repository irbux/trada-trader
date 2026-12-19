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

import errno
import os
import re
import shutil
import stat
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, assert_never

from trada_fetch.source import EodhdSource, FakeOpener, SourceError, adapter_hosts

if TYPE_CHECKING:
    from trada.prereg import Prereg
    from trada.research.ledger import Ledger
    from trada_fetch.source import Source

SEAL_AFTER = date(2011, 2, 1)


def _prerequisites(research: Path, prereg_dir: Path, registration_id: str,
                   config_path: str | None = None) -> tuple[list[str], Prereg | None]:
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


def _ledger(research: Path) -> Ledger:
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
    if prereg.schema == "trada/prereg/8":
        # A schema-8 registration names no vendor: the plan and the terms version come
        # from the adapter (draft section 4).
        plan, terms_version = getattr(source_obj, "plan", ""), getattr(source_obj, "terms_version", "")
        if not plan or not terms_version:
            raise SourceError("the selected adapter names no plan or no terms version")
    else:
        plan, terms_version = prereg.data_plan, "2026-12-08"
    meta = GenerationMeta(source_obj.name, plan, terms_version,
                          datetime.now(timezone.utc).isoformat(), SEAL_AFTER.isoformat(),
                          calendar.name, calendar.version, calendar.sha256)
    gen_id = _generation_id(cache, source_obj.name)
    manifest = write_generation(cache, gen_id, meta, bars=bars, dividends=dividends,
                                splits=splits, later=later)
    ledger = _ledger(research)
    ledger.append("fetch", {"generation_id": gen_id, "generation_digest": manifest["generation_digest"]})
    print(f"fetch bars: generation {gen_id} written")
    return 0


def _vendor_identity(prereg, source_obj) -> tuple[str, str, tuple[str, ...]]:
    """The vendor name, plan and excluded hosts (draft section 4). A schema-7 registration
    names its vendor. A schema-8 registration names no vendor: the identity comes from the
    selected adapter, and an empty vendor host list stops the command."""
    if prereg.schema != "trada/prereg/8":
        return prereg.data_source, prereg.data_plan, adapter_hosts(prereg.data_source)
    adapter = source_obj if source_obj is not None else EodhdSource()
    name = getattr(adapter, "name", "")
    plan = getattr(adapter, "plan", "")
    if not name or not plan:
        raise SourceError("the selected adapter names no source or no plan")
    hosts = adapter_hosts(name)
    if not hosts:
        raise SourceError(f"the adapter {name!r} has no vendor host list")
    return name, plan, hosts


def _check_generation(prereg, prereg_dir: Path, cache: Path, research: Path, *,
                      source_obj=None) -> dict:
    """Run every quality check on exactly the bounded train-1 rows (item 4). Shared by
    the preview check and the snapshot so both judge the same rows the same way. Returns
    a result dict; ``ok`` is true only when every check passes.

    For a schema-8 registration it also verifies the generation against the adapter, the
    field evidence schema 2 and the second-source input, runs check 12 on every vendor
    bar and the fixed-close (EEM) control on the final rows (draft 1.5, the flow)."""
    from trada.data.cache import BarPriceFormatError, PinnedReader, read_current
    from trada.data.bars import History
    from trada.data.calendar import load_calendar
    from trada.data.quality import (run_quality_checks, verify_confirmations,
                                    verify_supplied_notices, apply_supplies,
                                    verify_correct_facts, apply_corrections,
                                    confirmed_correction_issues, check_fixed_close,
                                    check_report_price, duplicate_entry_errors,
                                    verify_second_source_confirmations,
                                    clear_second_source_findings, SHV_FIRST_SESSION,
                                    CHECK_SECOND_SOURCE, CHECK_SPLIT_RATIO, split_ratio_lines)
    from trada.prereg import load_resolutions, registration_paths
    from trada_fetch.field_evidence import (verify_field_evidence, verify_field_evidence_2,
                                            FieldEvidenceError)
    from trada_fetch.second_source import (SecondSourceError, load_second_source,
                                           second_source_hosts)
    from trada_fetch.source_url import validate_source_url
    import json
    schema8 = prereg.schema == "trada/prereg/8"
    try:
        source_name, source_plan, vendor_hosts = _vendor_identity(prereg, source_obj)
    except SourceError as exc:
        return {"ok": False, "blocking": (), "messages": [f"vendor identity: {exc}"]}
    calendar = load_calendar(_calendar_path())
    gen_id = read_current(cache, source_name)
    # A legacy mixed generation carries the requested delivery end as its cutoff and
    # mixes later rows into the market files. The real path cannot isolate its training
    # prefix, so it is refused before any market row is read (review 7 / SME 6). The
    # current writer bounds the files at 2011-02-01 and keeps later rows separate.
    manifest_path = cache / "v1" / source_name / "generations" / gen_id / "manifest.json"
    try:
        manifest_doc = json.loads(manifest_path.read_text("utf-8"))
        cutoff_text = manifest_doc.get("cutoff_session")
        legacy = not (
            isinstance(cutoff_text, str)
            and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", cutoff_text)
            and date.fromisoformat(cutoff_text) <= SEAL_AFTER
        )
    except (OSError, ValueError, TypeError):
        manifest_doc, legacy = {}, True
    if legacy:
        return {"ok": False, "blocking": (),
                "messages": [f"generation {gen_id} is a legacy mixed generation; fetch a new generation"]}
    if schema8 and (manifest_doc.get("source") != source_name or manifest_doc.get("plan") != source_plan):
        # The generation must come from the selected adapter (draft section 4). This stops
        # the command before it reads a row.
        return {"ok": False, "blocking": (),
                "messages": [f"generation {gen_id}: its source or plan differs from the adapter {source_name!r}"]}
    try:
        reader = PinnedReader(cache, source_name, gen_id)
    except BarPriceFormatError as exc:
        return {"ok": False, "blocking": (), "messages": [str(exc)]}
    gen_digest = reader.manifest["generation_digest"]
    cutoff = SEAL_AFTER
    acceptance_dir = research / "acceptance"
    result: dict = {"ok": False, "messages": [], "blocking": (), "gen_id": gen_id,
                    "gen_digest": gen_digest, "reader": reader, "calendar": calendar,
                    "cutoff": cutoff, "source": source_name, "plan": source_plan,
                    "vendor_hosts": vendor_hosts}
    # Dated vendor field-definition evidence, never the fee schedule (item 8). A
    # malformed evidence file fails cleanly here (review 3).
    evidence_path = os.environ.get("TRADA_FIELD_EVIDENCE")
    if not evidence_path:
        result["messages"].append("TRADA_FIELD_EVIDENCE is required (dated vendor field documentation)")
        return result
    reference_counts = None
    try:
        evidence = json.loads(Path(evidence_path).read_text("utf-8"))
        common = dict(fee_sha256=prereg.fees.document_sha256,
                      fee_address=prereg.raw["fees"]["schedule"],
                      history_start=prereg.history_start.isoformat(),
                      history_end=prereg.history_end.isoformat(),
                      acceptance_dir=acceptance_dir)
        if schema8:
            close_form = None
            reference_counts = verify_field_evidence_2(evidence, source=source_name, **common)
        else:
            close_form = verify_field_evidence(evidence, prereg.field_definitions, **common)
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
    acceptance = prereg.acceptance if schema8 else None
    second = None
    second_hosts: tuple[str, ...] = ()
    if schema8:
        # The verified second-source input (draft 1.5). With no verified input the command
        # stops before it compares a value; check 12 is never skipped.
        second_hosts = second_source_hosts(acceptance["second_source"])
        try:
            second = load_second_source(
                evidence.get("second_source"), acceptance_dir,
                registered_name=acceptance["second_source"], symbols=required_symbols,
                scope_starts={**{s: prereg.history_start for s in required_symbols}, **symbol_starts},
                scope_end=cutoff, cutoff=cutoff)
        except SecondSourceError as exc:
            result["messages"].append(f"second source: {exc}")
            return result
        for symbol in sorted(history.symbols):
            for bar in history.bars_of(symbol):
                for field in ("open", "close"):
                    value = getattr(bar, field)
                    if value is not None:
                        try:
                            check_report_price(value)
                        except ValueError:
                            result["messages"].append(
                                f"vendor {symbol} {bar.day.isoformat()} {field}: "
                                "the delivered price does not fit the report price form"
                            )
                            return result
    checks = dict(required_start=prereg.history_start, required_end=cutoff,
                  required_symbols=required_symbols, symbol_starts=symbol_starts, notice_check=True)
    if schema8:
        checks.update(second_source=second.rows,
                      gross_error_limit_bps=acceptance["gross_error_limit_bps"])
    report = run_quality_checks(history, prereg.quality, **checks)
    raw_report = report
    verify = dict(cutoff=cutoff, vendor_hosts=vendor_hosts,
                  fee_sha256=prereg.fees.document_sha256, source_url_validator=validate_source_url)
    entries = tuple(resolutions)
    dup_errors: list[str] = []
    if schema8:
        # One finding, one entry: 2 entries that name the same raw finding are both
        # refused, and the finding stays blocking (draft 1.4, rule 4).
        refused, dup_errors = duplicate_entry_errors(entries)
        entries = tuple(r for r in entries if r.record_digest not in refused)
    # Order of work (draft 1.4), step 1: verify every entry against the raw findings and
    # the delivered rows. A correction of one field cannot invalidate a valid confirmation
    # of the other field of the same bar.
    verified, conf_errors = verify_confirmations(entries, report, history, acceptance_dir, **verify)
    supplies, supply_errors = verify_supplied_notices(entries, report, history, acceptance_dir,
                                                      schema8=schema8, **verify)
    corrections, corr_errors = verify_correct_facts(entries, report, history, acceptance_dir,
                                                    second_source_hosts=second_hosts,
                                                    schema8=schema8, **verify)
    # The report and the final rows must not depend on the order of the entries in the
    # resolutions file (PR #11 review round 1, finding 4): sort by symbol, session, field.
    corrections = tuple(sorted(corrections, key=lambda v: (v[1], v[2], v[7] if len(v) > 7 else "close")))
    supplies = tuple(sorted(supplies, key=lambda v: (v[1], v[2].ex_date, v[0].record_digest)))
    ss_verified: tuple = ()
    ss_errors: list[str] = []
    if schema8:
        ss_verified, ss_errors = verify_second_source_confirmations(
            entries, report, history, acceptance_dir, second_source_hosts=second_hosts, **verify)
        ss_verified = tuple(sorted(ss_verified, key=lambda v: (v[1].symbol, v[1].day,
                                                               v[1].inputs["field"], v[0].record_digest)))
    # Step 2: apply the verified notices and corrections together in this same process.
    # Step 3: run every check again on the final rows (items 17, 20, 25). Check 11 judges
    # the completed split row (A.8); a corrected close counts as confirmed for check 3.
    completed = apply_supplies(history, supplies)
    completed = apply_corrections(completed, corrections)
    if supplies or corrections:
        report = run_quality_checks(completed, prereg.quality, **checks)
        # A confirmation is verified on the rows that produce the final flags too: a
        # correction can change the digest of a later flag, and the entry for that new flag
        # is checked against the final rows (PR #9 round 3, follow-up 5; draft 1.4, step 6).
        final_verified, final_errors = verify_confirmations(entries, report, completed,
                                                            acceptance_dir, **verify)
        known = {r.record_digest for r in verified}
        verified = tuple(verified) + tuple(r for r in final_verified if r.record_digest not in known)
        conf_errors = list(conf_errors) + [e for e in final_errors if e not in conf_errors]
        # A check-12 entry always names the raw finding of the delivered rows (draft 1.4,
        # rule 1); it is never verified against a digest of the final rows. The refusal
        # below prints the raw digests of each surviving check-12 finding (PR #11 review
        # round 1, finding 3). New check-3 flags keep their final-row confirmation above.
    unresolved = confirmed_correction_issues(report.unresolved(verified),
                                             [(v[1], v[2], v[7]) for v in corrections])
    if schema8:
        # Step 4: a check-12 finding of the final rows is cleared by symbol, session and
        # field from the verified entries, when the value is the supported one.
        cleared: dict = {}
        for res, issue in ss_verified:
            field = issue.inputs["field"]
            bar = history.bar_on(issue.symbol, issue.day)
            cleared.setdefault((issue.symbol, issue.day, field), []).append(
                ("confirm_reported_value", getattr(bar, field)))
        for v in corrections:
            cleared.setdefault((v[1], v[2], v[7]), []).append(("correct_fact", v[5]))
        unresolved = clear_second_source_findings(unresolved, cleared, completed)
        # A check-12 finding that survives on the final rows is printed with the digests
        # of its raw finding (same symbol, session and field): the entry must name those.
        raw_by_key = {(i.symbol, i.day, i.inputs["field"]): i for i in raw_report.issues
                      if i.check == CHECK_SECOND_SOURCE}
        unresolved = tuple(raw_by_key.get((i.symbol, i.day, i.inputs["field"]), i)
                           if i.check == CHECK_SECOND_SOURCE else i for i in unresolved)
    result.update({"history": completed, "delivered": history, "report": report,
                   "raw_report": raw_report, "verified": verified,
                   "supplies": supplies, "corrections": corrections,
                   "evidence": evidence, "close_form": close_form,
                   "second_source": second, "second_source_hosts": second_hosts,
                   "reference_counts": reference_counts})
    result["second_source_confirmations"] = ss_verified
    result["messages"].extend(dup_errors)
    result["messages"].extend(conf_errors)
    result["messages"].extend(supply_errors)
    result["messages"].extend(corr_errors)
    result["messages"].extend(ss_errors)
    if schema8:
        # The fixed-close control reads the final rows (draft 1.4, the EEM control).
        session = date.fromisoformat(acceptance["fixed_close_session"])
        failure = check_fixed_close(completed, acceptance["fixed_close_symbol"], session,
                                    acceptance["fixed_close_usd"])
        if failure:
            result["messages"].append(failure)
        # Each raw check-12 finding has at most 1 disposition: only 1 entry is shared, a
        # close correction that joins the check-3 flag and the check-12 close finding
        # (criteria 7 to 9). A finding cleared by 2 entries is refused.
        from trada_fetch.acceptance import second_source_block
        block = second_source_block(prereg, raw_report=raw_report, second_source=second,
                                    confirmations=ss_verified, corrections=corrections,
                                    final_history=completed)
        # Each raw finding needs exactly 1 disposition before a snapshot is published
        # (PR #11 review round 1, finding 3): the guard refuses any other report.
        blocking = {i.record_digest for i in unresolved}
        for finding in block["findings"]:
            n = len(finding["dispositions"])
            if n > 1:
                result["messages"].append(f"finding {finding['digest']}: {n} "
                                          "entries clear it; exactly 1 is permitted")
            elif n == 0 and finding["digest"] not in blocking:
                result["messages"].append(f"finding {finding['digest']}: no entry names this raw finding; "
                                          "exactly 1 is required")
        for entry in block["applied"]:
            if not any(d in {f["digest"] for f in block["findings"]} for d in entry["finding_digests"]):
                result["messages"].append(f"entry {entry['record_digest']}: it names no raw check-12 finding")
        # Each committed check-12 confirmation must be an applied entry before a snapshot is
        # published, as the guard requires (PR #11 review round 2, finding 1). A stale entry
        # stops preview and snapshot. Check-3 confirmations (no field) are handled above.
        from trada.data.quality import entry_digest
        applied_digests = {e["entry_digest"] for e in block["applied"]}
        for r in resolutions:
            if r.kind == "confirm_reported_value" and r.field and entry_digest(r) not in applied_digests:
                result["messages"].append(f"resolution {r.record_digest}: the committed check-12 "
                                          "confirmation is not applied")
        delivered_bar = history.bar_on(acceptance["fixed_close_symbol"], session)
        result["fixed_close_outcome"] = (
            "as_delivered" if delivered_bar is not None and delivered_bar.close == acceptance["fixed_close_usd"]
            else "after_correct_fact")
    # A check-13 refusal names the split and the applied supply of its notice (owner
    # decision 6(b) of trada-0014). A stale entry is refused above and is never named here.
    resolutions_file = registration_paths(prereg_dir, prereg.id).resolutions.name
    applied_supplies = tuple(v[0] for v in supplies)
    for issue in unresolved:
        if issue.check == CHECK_SPLIT_RATIO:
            result["messages"].extend(split_ratio_lines(issue, applied_supplies, resolutions_file))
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
    if "bar_digest" in inputs:
        return inputs["bar_digest"]  # a check-12 finding binds the delivered bar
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
        extra = ""
        if i.check == 12:
            # A check-12 finding names its field and reason; the second-source value is
            # part of the digest and is never printed (draft 1.5, the flow, step 5).
            extra = f" field {i.inputs['field']} reason {i.inputs['reason']}"
        print(f"  {i.symbol} {i.day} check {i.check}{extra} record {i.record_digest} unchanged {unchanged}")


def _fetch_check(prereg, prereg_dir: Path, cache: Path, research: Path, source_obj=None) -> int:
    """A preview: run the same checks as the snapshot and accept nothing (item 4)."""
    res = _check_generation(prereg, prereg_dir, cache, research, source_obj=source_obj)
    if not res["ok"]:
        _print_refusal(res)
        return 64
    print(f"fetch check: preview passes ({len(res['report'].issues)} visible issue(s)); accepts nothing")
    return 0


def _remove_tree(path: Path) -> None:
    """Remove a directory tree without changing permissions on any file."""
    if path.is_symlink():
        path.unlink()
        return
    if not path.exists():
        return
    if not path.is_dir():
        path.unlink()
        return
    root_mode = path.lstat().st_mode
    if (root_mode & 0o700) != 0o700:
        path.chmod((root_mode & 0o7777) | 0o700)
    for root, dirnames, _ in os.walk(path, topdown=True, followlinks=False):
        root_path = Path(root)
        real_dirs: list[str] = []
        for name in dirnames:
            child = root_path / name
            if child.is_symlink():
                continue
            mode = child.lstat().st_mode
            if (mode & 0o700) != 0o700:
                child.chmod((mode & 0o7777) | 0o700)
            real_dirs.append(name)
        dirnames[:] = real_dirs
    shutil.rmtree(path)


_AT_FDCWD = -100
_RENAME_NOREPLACE = 1
_EXISTING_TARGET_REFUSAL = (
    "the target snapshot folder already exists; "
    "follow the manual recovery runbook in docs/price-cache.md"
)
_SYMLINK_REFUSAL = "the research directory must not contain symbolic links"
_SCAN_ERROR_REFUSAL = "cannot scan the research directory for symbolic links"
_HARDLINK_REFUSAL = "the ledger file and lock must not have hard links"
_LEDGER_INSPECT_REFUSAL = "cannot inspect the ledger file or lock"
_LEDGER_NEWLINE_REFUSAL = "the ledger file does not end with a newline"


def _rename_noreplace(src: Path, dst: Path) -> None:
    """Atomically rename ``src`` to ``dst`` without replacing an existing target."""
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        raise OSError(errno.ENOSYS, os.strerror(errno.ENOSYS))
    renameat2.argtypes = [
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    ]
    renameat2.restype = ctypes.c_int
    ctypes.set_errno(0)
    rc = renameat2(
        _AT_FDCWD,
        os.fsencode(src),
        _AT_FDCWD,
        os.fsencode(dst),
        _RENAME_NOREPLACE,
    )
    if rc != 0:
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err), str(src), None, str(dst))


@dataclass(frozen=True, slots=True)
class PublishSnapshot:
    number: int


@dataclass(frozen=True, slots=True)
class RefuseSnapshot:
    reason: str


SnapshotRecoveryDecision = PublishSnapshot | RefuseSnapshot


def _run_started_vintages(ledger_records: Sequence[object]) -> frozenset[int]:
    referenced: set[int] = set()
    for record in ledger_records:
        if not isinstance(record, Mapping) or record.get("type") != "run_started":
            continue
        data = record.get("data")
        if not isinstance(data, Mapping):
            continue
        identity = data.get("identity")
        if not isinstance(identity, Mapping):
            continue
        vintage = identity.get("vintage")
        if isinstance(vintage, int) and not isinstance(vintage, bool) and vintage > 0:
            referenced.add(vintage)
    return frozenset(referenced)


def decide_snapshot_recovery(
    ledger_records: Sequence[object],
    snapshots_dir: Path,
    *,
    committed_vintages: Collection[int] = (),
) -> SnapshotRecoveryDecision:
    """Validate receipt numbers and decide the next vintage to publish, or refuse."""
    from trada.research.guard import check_vintage_accepted_receipts

    checked = check_vintage_accepted_receipts(ledger_records)
    if checked.non_mapping:
        return RefuseSnapshot("the ledger has a malformed record")
    if checked.malformed:
        return RefuseSnapshot("the ledger has a malformed vintage_accepted record")
    if checked.duplicate_numbers:
        return RefuseSnapshot("the ledger has duplicate vintage_accepted records")
    if checked.numbers and max(checked.numbers) != len(checked.numbers):
        return RefuseSnapshot("the ledger has a gap in vintage_accepted receipt numbers")

    committed: set[int] = set()
    for num in committed_vintages:
        if not isinstance(num, int) or isinstance(num, bool) or num <= 0:
            return RefuseSnapshot("the committed vintages file has an invalid vintage number")
        if num in committed:
            return RefuseSnapshot("the committed vintages file has duplicate vintage numbers")
        committed.add(num)
    if committed and max(committed) != len(committed):
        return RefuseSnapshot("the committed vintages file has a gap in vintage numbers")

    if not committed.issubset(checked.numbers):
        return RefuseSnapshot("a committed vintage has no vintage_accepted receipt in the ledger")

    number = len(checked.numbers) + 1
    if number in _run_started_vintages(ledger_records):
        return RefuseSnapshot("the target snapshot vintage is already referenced")

    snap = snapshots_dir / f"vintage-{number}"
    if snap.exists() or snap.is_symlink():
        return RefuseSnapshot(_EXISTING_TARGET_REFUSAL)
    return PublishSnapshot(number=number)


def _check_research_no_symlinks(research: Path) -> RefuseSnapshot | None:
    """Walk the research folder without following links and refuse any link or scan error."""
    try:
        root_st = os.lstat(research)
        if stat.S_ISLNK(root_st.st_mode):
            return RefuseSnapshot(_SYMLINK_REFUSAL)
        if not stat.S_ISDIR(root_st.st_mode):
            return RefuseSnapshot(_SCAN_ERROR_REFUSAL)
        pending: list[Path] = [research]
        while pending:
            current = pending.pop()
            current_st = os.lstat(current)
            if stat.S_ISLNK(current_st.st_mode):
                return RefuseSnapshot(_SYMLINK_REFUSAL)
            if not stat.S_ISDIR(current_st.st_mode):
                return RefuseSnapshot(_SCAN_ERROR_REFUSAL)
            with os.scandir(current) as entries:
                for entry in entries:
                    entry_st = entry.stat(follow_symlinks=False)
                    if stat.S_ISLNK(entry_st.st_mode):
                        return RefuseSnapshot(_SYMLINK_REFUSAL)
                    if stat.S_ISDIR(entry_st.st_mode):
                        pending.append(Path(entry.path))
    except OSError:
        return RefuseSnapshot(_SCAN_ERROR_REFUSAL)
    return None


def _check_ledger_no_hardlinks(ledger: Ledger) -> RefuseSnapshot | None:
    """Refuse a ledger file or ledger lock file with a hard-link count above 1."""
    for path in (ledger.path, ledger.dir / ".lock"):
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            continue
        except OSError:
            return RefuseSnapshot(_LEDGER_INSPECT_REFUSAL)
        if stat.S_ISLNK(st.st_mode):
            return RefuseSnapshot(_SYMLINK_REFUSAL)
        if st.st_nlink > 1:
            return RefuseSnapshot(_HARDLINK_REFUSAL)
    return None


def _check_ledger_final_newline(ledger: Ledger) -> RefuseSnapshot | None:
    """Refuse a non-empty ledger file whose final byte is not a newline."""
    try:
        dir_fd = os.open(ledger.dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR) and ledger.dir.is_symlink():
            return RefuseSnapshot(_SYMLINK_REFUSAL)
        return RefuseSnapshot(_LEDGER_INSPECT_REFUSAL)
    try:
        try:
            fd = os.open(ledger.path.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dir_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return RefuseSnapshot(_SYMLINK_REFUSAL)
            return RefuseSnapshot(_LEDGER_INSPECT_REFUSAL)
    finally:
        os.close(dir_fd)
    try:
        st = os.fstat(fd)
        if st.st_nlink > 1:
            return RefuseSnapshot(_HARDLINK_REFUSAL)
        if not stat.S_ISREG(st.st_mode):
            return RefuseSnapshot(_LEDGER_INSPECT_REFUSAL)
        if st.st_size > 0:
            os.lseek(fd, -1, os.SEEK_END)
            if os.read(fd, 1) != b"\n":
                return RefuseSnapshot(_LEDGER_NEWLINE_REFUSAL)
    except OSError:
        return RefuseSnapshot(_LEDGER_INSPECT_REFUSAL)
    finally:
        os.close(fd)
    return None


def _evaluate_snapshot_decision(
    research: Path,
    prereg: Prereg,
    vintages_path: Path,
    ledger: Ledger,
    snapshots_dir: Path,
) -> SnapshotRecoveryDecision:
    """Verify research link rule, ledger and local vintages file, then decide publication."""
    from trada.canonical import CanonicalError
    from trada.prereg import PreregError, check_registration_names, load_vintages
    from trada.research.ledger import verify_records

    symlink_refusal = _check_research_no_symlinks(research)
    if symlink_refusal is not None:
        return symlink_refusal

    hardlink_refusal = _check_ledger_no_hardlinks(ledger)
    if hardlink_refusal is not None:
        return hardlink_refusal

    newline_refusal = _check_ledger_final_newline(ledger)
    if newline_refusal is not None:
        return newline_refusal

    try:
        records = ledger.records()
        chain_ok, chain_detail = verify_records(records)
    except (CanonicalError, OSError, ValueError, RecursionError):
        return RefuseSnapshot("cannot read or verify the run ledger")
    if not chain_ok:
        return RefuseSnapshot(f"the ledger chain is broken: {chain_detail}")

    committed_numbers: frozenset[int]
    if vintages_path.exists() or vintages_path.is_symlink():
        try:
            if vintages_path.read_bytes() == b"":
                committed_numbers = frozenset()
            else:
                vintages = load_vintages(vintages_path)
                check_registration_names(prereg, vintages=vintages)
                committed_numbers = frozenset(entry.number for entry in vintages.entries)
        except (PreregError, OSError, ValueError, RecursionError):
            return RefuseSnapshot("the committed vintages file is invalid or unreadable")
    else:
        committed_numbers = frozenset()

    return decide_snapshot_recovery(
        records,
        snapshots_dir,
        committed_vintages=committed_numbers,
    )


def _fetch_snapshot(
    prereg: Prereg,
    prereg_dir: Path,
    cache: Path,
    research: Path,
    source_obj: Source | None = None,
) -> int:
    """The owner's acceptance act (A.11 step 7, item 4). It runs every check on exactly
    the bounded train-1 rows in this same process and writes the snapshot, the report
    beside it and the ledger ``vintage_accepted`` record only when every check passes.
    It stages privately and publishes with one atomic rename; if the target folder already
    exists, it refuses without removing existing data. It prints the exact
    ``vintages.toml`` entry the owner commits."""
    from trada.canonical import canonical_dumps, hash_canonical
    from trada.data.cache import (BAR_COLUMNS, EVENT_COLUMNS, bar_to_row, events_to_rows,
                                  _csv_bytes, _file_entry, generation_digest, CACHE_SCHEMA)
    from trada.prereg import load_build, registration_paths
    from trada_fetch.acceptance import bound_bars, build_acceptance_report
    import json
    import fcntl
    import uuid
    res = _check_generation(prereg, prereg_dir, cache, research, source_obj=source_obj)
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
    pre_decision = _evaluate_snapshot_decision(
        research,
        prereg,
        paths.vintages,
        ledger,
        snapshots_dir,
    )
    if isinstance(pre_decision, RefuseSnapshot):
        print(f"refused: {pre_decision.reason}")
        return 64
    try:
        fd = os.open(research, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR) and research.is_symlink():
            print(f"refused: {_SYMLINK_REFUSAL}")
        else:
            print(f"refused: {_SCAN_ERROR_REFUSAL}")
        return 64
    locked = False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        locked = True
        decision = _evaluate_snapshot_decision(
            research,
            prereg,
            paths.vintages,
            ledger,
            snapshots_dir,
        )
        match decision:
            case RefuseSnapshot(reason=reason):
                print(f"refused: {reason}")
                return 64
            case PublishSnapshot(number=number):
                pass
            case _:
                assert_never(decision)
        snapshots_dir.mkdir(parents=True, exist_ok=True)
        predecessor = number - 1
        snap = snapshots_dir / f"vintage-{number}"
        staging = snapshots_dir / f".staging-{uuid.uuid4().hex}"
        os.mkdir(staging)
        files: list[dict] = []
        try:
            os.mkdir(staging / "bars")
            os.mkdir(staging / "events")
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
            manifest = {"schema": CACHE_SCHEMA, "source": res["source"], "plan": res["plan"],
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
            acc_report = build_acceptance_report(
                report, snapshot_digest=snap_digest, generation_id=gen_id, prereg=prereg,
                build=build, evidence=evidence, close_form=close_form, confirmations=verified,
                supplies=supplies, corrections=corrections, scope=scope, vintage=number,
                source=res["source"], plan=res["plan"], vendor_hosts=res["vendor_hosts"],
                second_source_hosts=res["second_source_hosts"], raw_report=res["raw_report"],
                second_source=res["second_source"],
                second_source_confirmations=res["second_source_confirmations"],
                final_history=res["history"], fixed_close_outcome=res.get("fixed_close_outcome"),
                reference_counts=res["reference_counts"])
            (staging / "report.json").write_text(canonical_dumps(acc_report), encoding="utf-8")
            acc_digest = hash_canonical(acc_report)
            receipt_data: dict[str, object] = {
                "number": number,
                "snapshot_digest": snap_digest,
                "acceptance_report_digest": acc_digest,
                "scope": scope,
            }
            if prereg.schema == "trada/prereg/8":
                receipt_data["bound_bars"] = bound_bars(
                    res["raw_report"], corrections, res["delivered"], res["second_source"]
                )
            for path in staging.rglob("*"):
                if path.is_file():
                    path.chmod(0o444)
            try:
                _rename_noreplace(staging, snap)
            except OSError as exc:
                if exc.errno in (errno.EEXIST, errno.ENOTEMPTY):
                    _remove_tree(staging)
                    print(f"refused: {_EXISTING_TARGET_REFUSAL}")
                    return 64
                raise
        except BaseException:
            _remove_tree(staging)
            raise
        ledger.append("vintage_accepted", receipt_data)
    finally:
        if locked:
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)
    print(f"fetch snapshot: vintage-{number} accepted (scope {scope}, read-only, rows <= {cutoff_text})")
    print(f"the owner commits this entry as prereg/{paths.vintages.name} (commit 4):")
    print("[[entry]]")
    print(f"number = {number}")
    print(f'snapshot_digest = "{snap_digest}"')
    print(f'source = "{res["source"]}"')
    print(f'plan = "{res["plan"]}"')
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
    if prereg is None:
        print("refused: the registration could not be loaded")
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
    if prereg.schema != "trada/prereg/8" and getattr(source_obj, "name", None) != prereg.data_source:
        # A schema-7 registration names its vendor: the selected source must be it
        # (draft section 4, item 1).
        print(f"refused: the source {getattr(source_obj, 'name', None)!r} is not the registered "
              f"source {prereg.data_source!r}")
        return 64
    try:
        if command == "bars":
            return _fetch_bars(source_obj, prereg, cache, research,
                               start or prereg.history_start, end or prereg.history_end)
        if command == "check":
            return _fetch_check(prereg, prereg_dir, cache, research, source_obj)
        if command == "snapshot":
            return _fetch_snapshot(prereg, prereg_dir, cache, research, source_obj)
    except SourceError as exc:
        print(f"refused: {exc}")
        return 64
    print(f"refused: unknown fetch command {command!r}")
    return 64