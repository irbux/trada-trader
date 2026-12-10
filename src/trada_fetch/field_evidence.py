"""Dated vendor field-definition evidence for acceptance (C.2, finding 2 / SME 2).

The broker fee schedule is not evidence of the vendor's price definitions. Each
registered field (open, close, volume) needs the vendor's own dated documentation
for the whole registered history range, with a saved copy under
``<research>/acceptance/``. The check verifies the hashes and dates, the whole-range
coverage, and that each quoted definition equals ``[data.field_definitions]``. A
field document equal to the fee document is rejected. An unknown or incompatible
definition rejects the whole vintage; no resolution clears it.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from trada.canonical import sha256_hex

FIELD_EVIDENCE_SCHEMA = "trada/field-evidence/1"
REQUIRED_FIELDS = ("open", "close", "volume")


class FieldEvidenceError(ValueError):
    """The field evidence is missing, undocumented, incompatible or the fee schedule."""


def verify_field_evidence(evidence: dict[str, Any], field_definitions: dict[str, Any], *,
                          fee_sha256: str, fee_address: str,
                          history_start: str, history_end: str,
                          acceptance_dir: Path) -> None:
    if evidence.get("schema") != FIELD_EVIDENCE_SCHEMA:
        raise FieldEvidenceError("unknown field-evidence schema")
    range_start = evidence.get("range_start")
    range_end = evidence.get("range_end")
    if not range_start or not range_end:
        raise FieldEvidenceError("the field evidence states no documented range")
    if range_start > history_start or range_end < history_end:
        raise FieldEvidenceError("the field evidence does not cover the whole registered range")
    fields = evidence.get("fields") or {}
    for name in REQUIRED_FIELDS:
        entry = fields.get(name)
        if not entry:
            raise FieldEvidenceError(f"field {name} has no dated vendor evidence")
        address = entry.get("address")
        retrieved = entry.get("retrieved_on")
        sha = entry.get("sha256")
        copy = entry.get("copy")
        quoted = entry.get("quoted")
        registered = entry.get("registered")
        if not address or not retrieved or not sha or not copy:
            raise FieldEvidenceError(f"field {name} evidence is incomplete")
        if sha == fee_sha256 or address == fee_address:
            raise FieldEvidenceError(f"field {name} uses the fee schedule as price evidence")
        saved = acceptance_dir / copy
        if not saved.is_file() or sha256_hex(saved.read_bytes()) != sha:
            raise FieldEvidenceError(f"field {name} saved copy digest does not match")
        expected = field_definitions[name]
        if quoted != expected or registered != expected:
            raise FieldEvidenceError(f"field {name} definition is unknown or incompatible")