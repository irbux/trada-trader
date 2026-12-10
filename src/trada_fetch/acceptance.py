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

from trada.canonical import hash_canonical

ACCEPTANCE_SCHEMA = "trada/acceptance/2"


def build_acceptance_report(report, *, snapshot_digest: str, generation_id: str,
                            prereg, build, evidence: dict, close_form: str,
                            confirmations: tuple, scope: str, vintage: int) -> dict[str, Any]:
    """The accepted report. ``report`` is the bounded quality report (every issue is a
    visible train-1 issue). ``confirmations`` are the verified confirmations applied."""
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
        "field_definitions": prereg.field_definitions,
        "field_evidence": {"digest": hash_canonical(evidence), "close_form": close_form,
                           "range_start": evidence.get("range_start"),
                           "range_end": evidence.get("range_end"),
                           "fields": evidence.get("fields", {})},
        "confirmations": [{"record_digest": r.record_digest, "kind": r.kind}
                          for r in confirmations],
        "visible_issues": [i.to_data() for i in report.issues],
        "visible_count": len(report.issues),
        "unknown_distribution_count": report.unknown_distribution_count,
    }