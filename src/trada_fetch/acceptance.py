"""The vintage acceptance report (design C.2, A.11, items 4, 8, 12).

``fetch snapshot`` runs every quality check on exactly the bounded train-1 rows in the
same process and writes this report beside the snapshot only when every check passes.
The report names the checked snapshot digest, the approved build and registration, the
field evidence with its per-field references, and one proposed registered close form.
The SME reviews it and records PASS before the owner commits the vintage (item 12).
The report holds detail only for sessions up to 2011-02-01; it prints no price or return.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING, Any, TypeAlias

from trada.canonical import decimal_str, hash_canonical
from trada_fetch.source import adapter_hosts

if TYPE_CHECKING:
    from datetime import date
    from decimal import Decimal
    from trada.data.bars import Bar, History
    from trada.data.quality import QualityReport
    from trada.prereg import Resolution
    from trada_fetch.second_source import SecondSourceInput

VerifiedCorrection: TypeAlias = tuple[
    "Resolution",
    str,
    "date",
    "Bar",
    "Decimal",
    "Decimal",
    tuple[dict[str, str], ...],
    str,
    tuple[str, ...],
]

ACCEPTANCE_SCHEMA = "trada/acceptance/2"
# A schema-8 registration gets schema 3: no close_form, and the blocks fixed_close,
# second_source_check and reference_counts (draft 1.5).
ACCEPTANCE_SCHEMA_3 = "trada/acceptance/3"

# The applicable B.2 source facts the SME reviews before a real vintage PASS (SME 11).
# The owner's field-evidence file supplies the dated vendor passage for each; the report
# carries the registered statement, the passage and the outstanding limits. The topics
# are the design B.2 questions (S2, review 4 / SME 4).
SOURCE_FACT_TOPICS = {
    "V9": "no-trade representation",
    "V13": "distribution basis and same-day split",
    "V14": "vendor treatment of cash distributions (capital gains, returns of capital)",
    "V15": "payment-date coverage back to 2005",
    "V17": "volume split adjustment and the adjusted_close formula",
    "V20": "declaration-date coverage of dividends and splits back to 2005",
}
SOURCE_FACT_LIMITS = [
    "Actual {source} field definitions, split notices and broker behavior remain unverified.",
    "The vendor passage must cover the whole registered range 2005-01-03 through 2026-12-04.",
    "A non-cash or due-bill distribution stops the snapshot; the cash type needs vendor evidence.",
]


def _source_facts(prereg, evidence: dict, source: str) -> dict[str, Any]:
    registered = {
        "V9": prereg.raw["data"]["fields"],
        "V13": "dividend amount as paid on the ex-date basis; a same-day split converts it once (A.8)",
        "V14": "cash distributions only; a non-cash or due-bill marker stops the data path (A.8)",
        "V15": "every distribution needs its payment date; a missing pay date stops the run (C.2 check 5)",
        "V17": prereg.raw["data"]["adjustment"],
        "V20": "declaration dates for dividends and splits back to 2005; a notice dated before "
               "the decision, or timed before the close, is known (A.8); a split with no known "
               "notice stops the snapshot (check 11); an undated cash distribution is posted at "
               "the ex-date close (A.8) and recorded as an unknown distribution",
    }
    supplied = evidence.get("source_facts", {}) if isinstance(evidence, dict) else {}
    facts: dict[str, Any] = {}
    # The first limit names the source of the report, not a fixed vendor (draft section 4).
    limits = [text.format(source=source.upper()) for text in SOURCE_FACT_LIMITS]
    for key, topic in SOURCE_FACT_TOPICS.items():
        passage = supplied.get(key, {}) if isinstance(supplied, dict) else {}
        facts[key] = {"topic": topic, "registered_statement": registered[key],
                      "vendor_passage": passage, "outstanding_limits": limits}
    return facts


def _correction_rows(corrections: tuple, schema3: bool) -> list[dict[str, Any]]:
    """The applied corrections (item 20): old value, new value, both sources, the field.
    Schema 3 adds the digest of the full committed entry for the guard (criterion 16)."""
    from trada.data.quality import entry_digest
    rows = []
    for item in corrections:
        r, symbol, day, _corrected, old, new, sources = item[:7]
        field = item[7] if len(item) > 7 else "close"
        row = {"record_digest": r.record_digest, "kind": r.kind,
               "replacement_digest": r.replacement_digest, "symbol": symbol,
               "day": day.isoformat(), "field": field,
               "sources": [{"source_url": s["source_url"], "host": s["host"], "sha256": s["sha256"]}
                           for s in sources]}
        if schema3:
            row.update({"old_value": decimal_str(old), "new_value": decimal_str(new),
                        "entry_digest": entry_digest(r),
                        "finding_digests": list(item[8]) if len(item) > 8 else [r.record_digest]})
        else:
            row.update({"old_close": decimal_str(old), "new_close": decimal_str(new)})
        rows.append(row)
    # A stable order by observation (PR #11 review round 1, finding 4).
    return sorted(rows, key=lambda r: (r["symbol"], r["day"], r["field"], r["record_digest"]))


def second_source_block(prereg, *, raw_report, second_source, confirmations: tuple,
                        corrections: tuple, final_history) -> dict[str, Any]:
    """The block ``second_source_check`` (draft 1.5): the rule, the verified inputs, the
    counts for each symbol and year, each raw finding with exactly 1 disposition, and each
    applied entry with the digest of the full committed entry and the final bar digest."""
    from trada.data.cache import bar_content_digest, bar_to_row
    from trada.data.quality import CHECK_SECOND_SOURCE, entry_digest
    acc = prereg.acceptance
    applied: list[dict[str, Any]] = []

    def final_digest(symbol, day):
        bar = final_history.bar_on(symbol, day)
        return bar_content_digest([bar_to_row(bar)]) if bar is not None else "-"

    raw = {i.record_digest: i for i in raw_report.issues if i.check == CHECK_SECOND_SOURCE}
    for res, issue in confirmations:
        applied.append({"entry_digest": entry_digest(res), "kind": res.kind,
                        "symbol": issue.symbol, "session": issue.day.isoformat(),
                        "field": issue.inputs["field"], "finding_digests": [res.record_digest],
                        "record_digest": res.record_digest,
                        "replacement_digest": res.replacement_digest,
                        "final_bar_digest": final_digest(issue.symbol, issue.day)})
    for item in corrections:
        res, symbol, day = item[0], item[1], item[2]
        joined = list(item[8]) if len(item) > 8 else [res.record_digest]
        if not any(d in raw for d in joined):
            continue  # an item 20 correction that clears no check-12 finding
        applied.append({"entry_digest": entry_digest(res), "kind": res.kind, "symbol": symbol,
                        "session": day.isoformat(), "field": item[7], "finding_digests": joined,
                        "record_digest": res.record_digest,
                        "replacement_digest": res.replacement_digest,
                        "final_bar_digest": final_digest(symbol, day)})
    applied.sort(key=lambda e: (e["symbol"], e["session"], e["field"], e["kind"], e["entry_digest"]))
    by_finding: dict[str, list[dict]] = {}
    for entry in applied:
        for d in entry["finding_digests"]:
            by_finding.setdefault(d, []).append(entry)
    findings = []
    for digest, issue in raw.items():
        listed = by_finding.get(digest, [])
        findings.append({"digest": digest, "symbol": issue.symbol, "session": issue.day.isoformat(),
                         "field": issue.inputs["field"], "reason": issue.inputs["reason"],
                         "record_digest": issue.inputs["bar_digest"],
                         "dispositions": [{"entry_digest": e["entry_digest"], "kind": e["kind"]}
                                          for e in listed]})
    return {
        "rule": {"second_source": acc["second_source"],
                 "fields": list(acc["second_source_fields"]),
                 "gross_error_limit_bps": decimal_str(acc["gross_error_limit_bps"]),
                 "scope": acc["second_source_scope"],
                 "missing_second_source_bar": acc["missing_second_source_bar"]},
        "inputs": {s: dict(v) for s, v in second_source.inputs.items()},
        "counts": raw_report.second_source_counts,
        "findings": findings,
        "applied": applied,
    }


def bound_bars(
    raw_report: QualityReport,
    corrections: Sequence[VerifiedCorrection],
    delivered_history: History,
    second_source: SecondSourceInput,
) -> list[dict[str, object]]:
    """Build the ``bound_bars`` rows for a schema-8 ``vintage_accepted`` ledger record.

    One row per bar with a raw check-12 finding or a correction, ordered by symbol then
    session. Second-source prices are stored with ``decimal_str`` to preserve exact scale.
    """
    from trada.data.cache import bar_content_digest, bar_to_row
    from trada.data.quality import CHECK_SECOND_SOURCE

    keys: set[tuple[str, date]] = {
        (i.symbol, i.day) for i in raw_report.issues
        if i.check == CHECK_SECOND_SOURCE and i.day is not None
    }
    for _res, symbol, day, _corrected, _old, _new, _sources, _field, _joined in corrections:
        keys.add((symbol, day))
    rows: list[dict[str, object]] = []
    for symbol, day in sorted(keys):
        bar = delivered_history.bar_on(symbol, day)
        if bar is None:
            raise ValueError(f"bound bar {symbol} {day.isoformat()} is missing from delivered history")
        pair = second_source.rows.get(symbol, {}).get(day)
        second_data: dict[str, str] | None = (
            None if pair is None
            else {"open": decimal_str(pair[0]), "close": decimal_str(pair[1])}
        )
        rows.append({
            "symbol": symbol,
            "session": day.isoformat(),
            "delivered_bar_digest": bar_content_digest([bar_to_row(bar)]),
            "second_source": second_data,
        })
    return rows


def build_acceptance_report(report, *, snapshot_digest: str, generation_id: str,
                            prereg, build, evidence: dict, close_form: str | None,
                            confirmations: tuple, scope: str, vintage: int,
                            supplies: tuple = (), corrections: tuple = (),
                            source: str | None = None, plan: str | None = None,
                            vendor_hosts: tuple = (), second_source_hosts: tuple = (),
                            raw_report=None, second_source=None,
                            second_source_confirmations: tuple = (), final_history=None,
                            fixed_close_outcome: str | None = None,
                            reference_counts: dict | None = None) -> dict[str, Any]:
    """The accepted report. ``report`` is the bounded quality report (every issue is a
    visible train-1 issue). ``confirmations`` are the verified confirmations applied.
    ``supplies`` are the verified split notices applied (item 17); ``corrections`` are the
    verified corrections (items 20 and 25). The snapshot stores the completed rows and the
    guarded run reads only the snapshot. For a schema-8 registration the report has schema
    3: the source, the plan and the vendor hosts come from the verified adapter and
    generation (draft section 4), and the report adds the blocks of draft 1.5."""
    from trada.data.quality import entry_digest
    schema3 = prereg.schema == "trada/prereg/8"
    source = source or prereg.data_source
    plan = plan or prereg.data_plan
    hosts = tuple(vendor_hosts) or adapter_hosts(source)
    supply_rows = []
    for r, symbol, completed in supplies:
        row = {"record_digest": r.record_digest, "kind": r.kind,
               "replacement_digest": r.replacement_digest, "symbol": symbol,
               "ex_date": completed.ex_date.isoformat(),
               "announced_on": completed.announced_on.isoformat(),
               "announcement_evidence_kind": completed.evidence_kind,
               "announcement_time": completed.announced_at.isoformat()
               if completed.announced_at is not None else ""}
        if schema3:
            row["entry_digest"] = entry_digest(r)
        supply_rows.append(row)
    field_evidence = {"digest": hash_canonical(evidence),
                      "range_start": evidence.get("range_start"),
                      "range_end": evidence.get("range_end"),
                      "fields": evidence.get("fields", {})}
    if schema3:
        field_evidence["source"] = evidence.get("source")
    else:
        field_evidence["close_form"] = close_form
    out: dict[str, Any] = {
        "schema": ACCEPTANCE_SCHEMA_3 if schema3 else ACCEPTANCE_SCHEMA,
        "passing": True,
        "scope": scope,
        "vintage": vintage,
        "snapshot_digest": snapshot_digest,
        "generation_id": generation_id,
        "registration": {"id": prereg.id, "sha256": prereg.sha256},
        "build": {"code_commit": build.code_commit,
                  "source_tree_digest": build.source_tree_digest,
                  "settings_digest": build.settings_digest, "sha256": build.sha256},
        # The registered source facts the SME reviews (SME 4).
        "source": source,
        "plan": plan,
        "terms": prereg.raw["data"]["terms"],
        # The data-vendor hosts a confirmation must not use as its independent source
        # (ruling L-4). The guard reads these so trada never imports trada_fetch.
        "vendor_hosts": list(hosts),
        "field_definitions": prereg.field_definitions,
        "field_evidence": field_evidence,
        # The applicable B.2 source facts with outstanding limits for the SME PASS note.
        "source_facts": _source_facts(prereg, evidence, source),
        "confirmations": [{"record_digest": r.record_digest, "kind": r.kind}
                          for r in confirmations],
        # The applied split notices (item 17). The guard binds each resolutions-file
        # supply to this list, so an unapplied supply cannot enter a guarded run. The
        # evidence kind and time let the reviewer check the A.8 cutoff.
        "supplies": supply_rows,
        # The applied corrections (item 20): old value, new value and both sources.
        "corrections": _correction_rows(corrections, schema3),
        "visible_issues": [i.to_data() for i in report.issues],
        "visible_count": len(report.issues),
        "unknown_distribution_count": report.unknown_distribution_count,
    }
    if schema3:
        acc = prereg.acceptance
        out["second_source_hosts"] = list(second_source_hosts)
        out["fixed_close"] = {"symbol": acc["fixed_close_symbol"],
                              "session": acc["fixed_close_session"],
                              "value": decimal_str(acc["fixed_close_usd"]),
                              "outcome": fixed_close_outcome}
        out["second_source_check"] = second_source_block(
            prereg, raw_report=raw_report, second_source=second_source,
            confirmations=second_source_confirmations, corrections=corrections,
            final_history=final_history)
        out["reference_counts"] = {"information_only": True,
                                   "copy": reference_counts["copy"],
                                   "sha256": reference_counts["sha256"],
                                   "counts": reference_counts["counts"]}
    return out
