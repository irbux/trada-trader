"""Dated vendor field-definition evidence for acceptance (C.2, items 8 and 12).

The broker fee schedule is not evidence of the vendor's price definitions. The owner
supplies one field-evidence file: for the open, the close and the volume, the vendor
document address, its retrieval date, the SHA-256 of a saved copy and the quoted
definition. The check verifies the hash, a real date, that the quoted text occurs in
the saved copy, and that the document is not the fee document. Whether the quoted
definitions match ``[data.field_definitions]`` for the whole range, and which close
form applies, is a human judgement: the SME reviews the acceptance report before the
owner commits the vintage (item 12). The code proposes one registered close form.
"""

from __future__ import annotations

import json
import re
from datetime import date
from pathlib import Path
from typing import Any

from trada.canonical import sha256_hex

FIELD_EVIDENCE_SCHEMA = "trada/field-evidence/1"
# A schema-8 registration requires schema 2 (draft 1.5). The registration schema selects
# the verifier; the evidence file cannot select it.
FIELD_EVIDENCE_SCHEMA_2 = "trada/field-evidence/2"
_SCHEMA_2_KEYS = frozenset({"schema", "source", "range_start", "range_end", "fields",
                            "second_source", "reference_counts", "source_facts"})
REQUIRED_FIELDS = ("open", "close", "volume")
_PENDING = frozenset({"undated", "pending", "date pending", "source pending", ""})
# The registered broker fee document (A.4). Its address is not the title; the address
# check needs the actual document URL so the fee schedule cannot pose as price evidence.
# The confirmation check binds the same document by its host (trada.data.quality).
FEE_DOCUMENT_ADDRESS = "https://files.alpaca.markets/disclosures/library/BrokFeeSched.pdf"


class FieldEvidenceError(ValueError):
    """The field evidence is missing, undated, absent from the copy or the fee schedule."""


def _valid_date(text: Any, where: str) -> str:
    if not isinstance(text, str) or text.strip().lower() in _PENDING:
        raise FieldEvidenceError(f"{where} has no verified retrieval date")
    # Only canonical ISO dates (YYYY-MM-DD); a basic-format date is refused (S1).
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise FieldEvidenceError(f"{where} retrieval date must be a canonical ISO date (YYYY-MM-DD)")
    try:
        date.fromisoformat(text)
    except ValueError:
        raise FieldEvidenceError(f"{where} retrieval date is invalid")
    return text


def _valid_range_date(text: Any, where: str) -> date:
    # The coverage bounds must be canonical ISO date strings, not integers or a
    # basic-format date (review 11, S1). The coverage comparison uses parsed dates.
    if not isinstance(text, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise FieldEvidenceError(f"{where} must be a canonical ISO date string (YYYY-MM-DD)")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise FieldEvidenceError(f"{where} is not a valid ISO date")


def verify_field_evidence(evidence: Any, field_definitions: dict[str, Any], *,
                          fee_sha256: str, fee_address: str,
                          history_start: str, history_end: str,
                          acceptance_dir: Path) -> str:
    """Verify the dated vendor document and return its one proposed close form.

    Each quoted definition must occur in the saved copy, the retrieval dates must be
    real (not pending), the saved-copy hash must match, the address must be a real source
    address, and the document must not be the fee schedule. The coverage bounds must be
    typed ISO dates. The close form must be a registered accepted form. A malformed
    evidence file (not a mapping) fails cleanly (review 3).
    """
    if not isinstance(evidence, dict):
        raise FieldEvidenceError("the field evidence is not a mapping")
    if evidence.get("schema") != FIELD_EVIDENCE_SCHEMA:
        raise FieldEvidenceError("unknown field-evidence schema")
    _check_coverage(evidence, history_start, history_end)
    close_form = evidence.get("close_form")
    if not close_form or close_form not in field_definitions["close_accepted_forms"]:
        raise FieldEvidenceError("the field evidence documents no accepted close form")
    _check_fields(evidence, fee_sha256=fee_sha256, fee_address=fee_address,
                  acceptance_dir=acceptance_dir)
    return close_form


def _check_coverage(evidence: dict, history_start: str, history_end: str) -> None:
    range_start = _valid_range_date(evidence.get("range_start"), "range_start")
    range_end = _valid_range_date(evidence.get("range_end"), "range_end")
    if range_start > date.fromisoformat(history_start) or range_end < date.fromisoformat(history_end):
        raise FieldEvidenceError("the field evidence does not cover the whole registered range")


def _check_fields(evidence: dict, *, fee_sha256: str, fee_address: str, acceptance_dir: Path) -> None:
    """The 4 checks of each field entry: the hash, a real date, the quotation in the
    saved copy, and not the fee document (item 8)."""
    fields = evidence.get("fields")
    if not isinstance(fields, dict):
        raise FieldEvidenceError("the field evidence has no field mapping")
    for name in REQUIRED_FIELDS:
        entry = fields.get(name)
        if not isinstance(entry, dict):
            raise FieldEvidenceError(f"field {name} has no dated vendor evidence")
        address = entry.get("address")
        retrieved = entry.get("retrieved_on")
        sha = entry.get("sha256")
        copy = entry.get("copy")
        quoted = entry.get("quoted")
        if not address or not retrieved or not sha or not copy or not quoted:
            raise FieldEvidenceError(f"field {name} evidence is incomplete")
        if not isinstance(address, str) or "://" not in address:
            raise FieldEvidenceError(f"field {name} address is not a real source address")
        _valid_date(retrieved, f"field {name}")
        if sha == fee_sha256 or address == fee_address or address == FEE_DOCUMENT_ADDRESS:
            raise FieldEvidenceError(f"field {name} uses the fee schedule as price evidence")
        saved = acceptance_dir / copy
        if not saved.is_file() or sha256_hex(saved.read_bytes()) != sha:
            raise FieldEvidenceError(f"field {name} saved copy digest does not match")
        # The quotation must actually occur in the saved document (review 4 / SME 4).
        if quoted not in saved.read_text("utf-8"):
            raise FieldEvidenceError(f"field {name} quotation is absent from the saved document")


def verify_field_evidence_2(evidence: Any, *, source: str, fee_sha256: str, fee_address: str,
                            history_start: str, history_end: str,
                            acceptance_dir: Path) -> dict[str, Any]:
    """Verify field evidence schema 2 for a schema-8 registration (draft 1.5).

    It keeps the 4 checks of each field entry and the coverage of the registered range.
    ``close_form`` is removed and refused. ``source`` must equal the name of the selected
    adapter and the source of the generation. ``second_source`` is checked by the
    second-source reader. ``reference_counts`` is required: the copy and its SHA-256 are
    verified, and the counts are read from the verified file for the report; no count
    decides anything. Return the verified reference counts."""
    if not isinstance(evidence, dict):
        raise FieldEvidenceError("the field evidence is not a mapping")
    if evidence.get("schema") != FIELD_EVIDENCE_SCHEMA_2:
        raise FieldEvidenceError("a schema-8 registration requires field evidence schema "
                                 f"{FIELD_EVIDENCE_SCHEMA_2!r}")
    if "close_form" in evidence:
        raise FieldEvidenceError("field evidence schema 2 has no close_form")
    extra = set(evidence) - _SCHEMA_2_KEYS
    if extra:
        raise FieldEvidenceError(f"unknown field-evidence key: {', '.join(sorted(extra))}")
    if evidence.get("source") != source:
        raise FieldEvidenceError(f"the field evidence source {evidence.get('source')!r} is not the "
                                 f"source of the generation and the adapter {source!r}")
    _check_coverage(evidence, history_start, history_end)
    _check_fields(evidence, fee_sha256=fee_sha256, fee_address=fee_address,
                  acceptance_dir=acceptance_dir)
    counts = evidence.get("reference_counts")
    if not isinstance(counts, dict) or set(counts) != {"copy", "sha256"}:
        raise FieldEvidenceError("reference_counts must hold exactly copy and sha256")
    copy = counts["copy"]
    if not isinstance(copy, str) or not copy or copy.startswith("/") or ".." in Path(copy).parts:
        raise FieldEvidenceError("reference_counts.copy must be below the acceptance folder")
    saved = acceptance_dir / copy
    try:
        raw = saved.read_bytes()
    except OSError as exc:
        raise FieldEvidenceError(f"the reference count file is missing: {exc}") from exc
    if sha256_hex(raw) != counts["sha256"]:
        raise FieldEvidenceError("the reference count file digest does not match")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FieldEvidenceError("the reference count file is not JSON") from exc
    return {"copy": copy, "sha256": counts["sha256"], "counts": data}