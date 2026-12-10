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

from datetime import date
from pathlib import Path
from typing import Any

from trada.canonical import sha256_hex

FIELD_EVIDENCE_SCHEMA = "trada/field-evidence/1"
REQUIRED_FIELDS = ("open", "close", "volume")
_PENDING = frozenset({"undated", "pending", "date pending", "source pending", ""})


class FieldEvidenceError(ValueError):
    """The field evidence is missing, undocumented, incompatible or the fee schedule."""


def _valid_date(text: Any, where: str) -> str:
    if not isinstance(text, str) or text.strip().lower() in _PENDING:
        raise FieldEvidenceError(f"{where} has no verified retrieval date")
    try:
        date.fromisoformat(text)
    except ValueError:
        raise FieldEvidenceError(f"{where} retrieval date is invalid")
    return text


def verify_field_evidence(evidence: dict[str, Any], field_definitions: dict[str, Any], *,
                          fee_sha256: str, fee_address: str,
                          history_start: str, history_end: str,
                          acceptance_dir: Path) -> str:
    """Verify the dated vendor document and return its documented close form (R-7/SME 1).
    Each quoted definition must appear in the saved copy, the retrieval dates must be
    real (not pending), and the close form must be a documented accepted form."""
    if evidence.get("schema") != FIELD_EVIDENCE_SCHEMA:
        raise FieldEvidenceError("unknown field-evidence schema")
    range_start = evidence.get("range_start")
    range_end = evidence.get("range_end")
    if not range_start or not range_end:
        raise FieldEvidenceError("the field evidence states no documented range")
    if range_start > history_start or range_end < history_end:
        raise FieldEvidenceError("the field evidence does not cover the whole registered range")
    close_form = evidence.get("close_form")
    if not close_form or close_form not in field_definitions["close_accepted_forms"]:
        raise FieldEvidenceError("the field evidence documents no accepted close form")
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
        _valid_date(retrieved, f"field {name}")
        if sha == fee_sha256 or address == fee_address:
            raise FieldEvidenceError(f"field {name} uses the fee schedule as price evidence")
        saved = acceptance_dir / copy
        if not saved.is_file() or sha256_hex(saved.read_bytes()) != sha:
            raise FieldEvidenceError(f"field {name} saved copy digest does not match")
        expected = field_definitions[name]
        if quoted != expected or registered != expected:
            raise FieldEvidenceError(f"field {name} definition is unknown or incompatible")
        # The quotation must actually appear in the saved document (SME 1).
        if quoted not in saved.read_text("utf-8"):
            raise FieldEvidenceError(f"field {name} quotation is absent from the saved document")
    return close_form