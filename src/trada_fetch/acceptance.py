"""The vintage acceptance report (design C.2, A.11, items 4, 8, 12).

``fetch snapshot`` runs every quality check on exactly the bounded train-1 rows in the
same process and writes this report beside the snapshot only when every check passes.
The report names the checked snapshot digest, the approved build and registration, the
field evidence with its per-field references, and one proposed registered close form.
The SME reviews it and records PASS before the owner commits the vintage (item 12).
The report holds detail only for sessions up to 2011-02-01; it prints no price or return.
"""

from __future__ import annotations

from typing import Any

from trada.canonical import decimal_str, hash_canonical
from trada_fetch.source import adapter_hosts

ACCEPTANCE_SCHEMA = "trada/acceptance/2"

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
    "Actual EODHD field definitions, split notices and broker behavior remain unverified.",
    "The vendor passage must cover the whole registered range 2005-01-03 through 2026-12-04.",
    "A non-cash or due-bill distribution stops the snapshot; the cash type needs vendor evidence.",
]


def _source_facts(prereg, evidence: dict) -> dict[str, Any]:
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
    for key, topic in SOURCE_FACT_TOPICS.items():
        passage = supplied.get(key, {}) if isinstance(supplied, dict) else {}
        facts[key] = {"topic": topic, "registered_statement": registered[key],
                      "vendor_passage": passage, "outstanding_limits": SOURCE_FACT_LIMITS}
    return facts


def build_acceptance_report(report, *, snapshot_digest: str, generation_id: str,
                            prereg, build, evidence: dict, close_form: str,
                            confirmations: tuple, scope: str, vintage: int,
                            supplies: tuple = (), corrections: tuple = ()) -> dict[str, Any]:
    """The accepted report. ``report`` is the bounded quality report (every issue is a
    visible train-1 issue). ``confirmations`` are the verified confirmations applied.
    ``supplies`` are the verified split notices applied (item 17); ``corrections`` are the
    verified close corrections (item 20). The snapshot stores the completed rows and the
    guarded run reads only the snapshot."""
    return {
        "schema": ACCEPTANCE_SCHEMA,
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
        "source": prereg.data_source,
        "plan": prereg.data_plan,
        "terms": prereg.raw["data"]["terms"],
        # The data-vendor hosts a confirmation must not use as its independent source
        # (ruling L-4). The guard reads these so trada never imports trada_fetch.
        "vendor_hosts": list(adapter_hosts(prereg.data_source)),
        "field_definitions": prereg.field_definitions,
        "field_evidence": {"digest": hash_canonical(evidence), "close_form": close_form,
                           "range_start": evidence.get("range_start"),
                           "range_end": evidence.get("range_end"),
                           "fields": evidence.get("fields", {})},
        # The applicable B.2 source facts with outstanding limits for the SME PASS note.
        "source_facts": _source_facts(prereg, evidence),
        "confirmations": [{"record_digest": r.record_digest, "kind": r.kind}
                          for r in confirmations],
        # The applied split notices (item 17). The guard binds each resolutions-file
        # supply to this list, so an unapplied supply cannot enter a guarded run. The
        # evidence kind and time let the reviewer check the A.8 cutoff.
        "supplies": [{"record_digest": r.record_digest, "kind": r.kind,
                      "replacement_digest": r.replacement_digest, "symbol": symbol,
                      "ex_date": completed.ex_date.isoformat(),
                      "announced_on": completed.announced_on.isoformat(),
                      "announcement_evidence_kind": completed.evidence_kind,
                      "announcement_time": completed.announced_at.isoformat()
                      if completed.announced_at is not None else ""}
                     for r, symbol, completed in supplies],
        # The applied close corrections (item 20): old value, new value and both sources.
        "corrections": [{"record_digest": r.record_digest, "kind": r.kind,
                         "replacement_digest": r.replacement_digest, "symbol": symbol,
                         "day": day.isoformat(), "old_close": decimal_str(old),
                         "new_close": decimal_str(new),
                         "sources": [{"source_url": s["source_url"], "host": s["host"],
                                      "sha256": s["sha256"]} for s in sources]}
                        for r, symbol, day, _corrected, old, new, sources in corrections],
        "visible_issues": [i.to_data() for i in report.issues],
        "visible_count": len(report.issues),
        "unknown_distribution_count": report.unknown_distribution_count,
    }