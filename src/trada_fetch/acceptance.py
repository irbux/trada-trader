"""The vintage acceptance procedure (design C.2, A.11).

It verifies the dated field definitions of the source against the registration,
runs the quality checks, and writes the acceptance report. Before the runner is
frozen, the printed report holds detail only for the first training window and
its warm-up (sessions up to 2011-02-01); later detail is sealed. It prints no
price and no return.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

from trada.canonical import hash_canonical
from trada.data.bars import History
from trada.data.quality import QualityThresholds, run_quality_checks

SEAL_AFTER = date(2011, 2, 1)
REJECTED_CLOSE_FORMS = frozenset({"single_venue", "with_extended_hours_trades",
                                  "quote_midpoint", "adjusted_price", "unknown"})


class AcceptanceError(ValueError):
    """The source field definitions are unknown or incompatible."""


@dataclass(frozen=True)
class FieldDoc:
    """The dated documentation of the source's daily fields."""

    open_definition: str
    close_definition: str
    close_form: str
    volume_definition: str
    document_sha256: str
    document_date: str


def verify_field_definitions(doc: FieldDoc, field_definitions: dict[str, Any]) -> None:
    if doc.close_form in REJECTED_CLOSE_FORMS:
        raise AcceptanceError(f"close form {doc.close_form!r} is rejected")
    if doc.close_form not in field_definitions["close_accepted_forms"]:
        raise AcceptanceError(f"close form {doc.close_form!r} is not an accepted form")
    if doc.open_definition != field_definitions["open"]:
        raise AcceptanceError("the open definition differs from the registration")
    if doc.close_definition != field_definitions["close"]:
        raise AcceptanceError("the close definition differs from the registration")
    if doc.volume_definition != field_definitions["volume"]:
        raise AcceptanceError("the volume definition differs from the registration")


def run_acceptance(history: History, thresholds: QualityThresholds, *,
                   required_start: date, required_end: date,
                   field_doc: FieldDoc, field_definitions: dict[str, Any],
                   seal_after: date = SEAL_AFTER) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Return (visible report, sealed detail). The visible report holds no count,
    date, symbol or diagnostic for a session after the seal; the later detail is a
    separate artifact whose digest the ledger records (A.11, R6/S12)."""
    verify_field_definitions(field_doc, field_definitions)
    report = run_quality_checks(history, thresholds, required_start=required_start,
                                required_end=required_end)
    visible = [i.to_data() for i in report.issues if i.day is None or i.day <= seal_after]
    sealed = [i.to_data() for i in report.issues if i.day is not None and i.day > seal_after]
    sealed_digest = hash_canonical(sealed)
    visible_report = {
        "schema": "trada/acceptance/1",
        "field_definitions_ok": report.field_definitions_ok,
        "field_document": {"sha256": field_doc.document_sha256, "date": field_doc.document_date,
                           "close_form": field_doc.close_form},
        "visible_issues": visible,
        "visible_count": len(visible),
        "later_sessions": "sealed",
        "sealed_digest": sealed_digest,
        "unknown_distribution_count": report.unknown_distribution_count,
    }
    return visible_report, sealed