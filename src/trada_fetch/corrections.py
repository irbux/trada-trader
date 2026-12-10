"""Apply committed factual corrections to a generation before acceptance (R-4, R-10).

A correction is keyed by symbol and record identity, binds to a flagged vendor row,
and needs independent issuer evidence: a saved copy whose SHA-256 and date are verified
at check time. A replacement row carries every cache event field. A documented
termination enters the rows only through a document_termination resolution with the
consideration rate. Before runner_frozen, a public resolution for a session after the
train-1 cutoff is refused (C.2).
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from trada.data.cache import EVENT_COLUMNS, event_record_identity
from trada.data.quality import CorrectionError, verify_issuer_evidence

_FACTUAL = frozenset({"supply_missing_fact", "correct_fact"})


def apply_corrections(reader, resolutions, acceptance_dir: Path, *, cutoff: date,
                      frozen: bool) -> tuple[dict, dict, list[dict], list[str]]:
    """Return (events_by_symbol, terminations_by_symbol, applied, errors). The vendor
    generation is preserved; only validated corrections change the candidate rows."""
    events: dict[str, list[dict[str, str]]] = {}
    terminations: dict[str, Any] = {}
    for symbol in reader.symbols():
        d, sp, t = reader.events(symbol)
        from trada.data.cache import events_to_rows
        events[symbol] = events_to_rows(d, sp, t)
    applied: list[dict] = []
    errors: list[str] = []
    cutoff_text = cutoff.isoformat()
    for res in resolutions:
        if not res.valid():
            continue
        try:
            verify_issuer_evidence(res.independent_source, acceptance_dir)
        except CorrectionError as exc:
            errors.append(f"resolution {res.record_digest}: {exc}")
            continue
        if res.kind == "document_termination":
            # R-10: a documented termination carries the consideration rate.
            row = dict(res.replacement) if res.replacement else {}
            symbol = row.get("symbol") or _symbol_for(res, events)
            ex = row.get("ex_date", "")
            if not symbol or not ex:
                errors.append(f"resolution {res.record_digest}: termination needs a symbol and date")
                continue
            if not frozen and ex > cutoff_text:
                errors.append(f"resolution {res.record_digest}: post-cutoff session before runner_frozen")
                continue
            from trada.data.events import Termination
            from decimal import Decimal
            rate = row.get("amount", "")
            terminations[symbol] = Termination(symbol, date.fromisoformat(ex),
                                               Decimal(rate) if rate else None)
            applied.append({"record_digest": res.record_digest, "symbol": symbol,
                            "kind": "document_termination"})
            continue
        if res.kind not in _FACTUAL or not res.replacement:
            continue
        replacement = dict(res.replacement)
        symbol = replacement.get("symbol") or _symbol_for(res, events)
        if not symbol or symbol not in events:
            errors.append(f"resolution {res.record_digest}: no affected instrument")
            continue
        # The replacement must match its declared digest and the vendor row identity.
        from trada.data.cache import event_content_digest
        row = {k: replacement.get(k, "") for k in EVENT_COLUMNS}
        if event_content_digest([row]) != res.replacement_digest:
            errors.append(f"resolution {res.record_digest}: replacement digest differs")
            continue
        ex = row.get("ex_date", "")
        if not frozen and ex > cutoff_text:
            errors.append(f"resolution {res.record_digest}: post-cutoff session before runner_frozen")
            continue
        matched = False
        for i, vendor in enumerate(events[symbol]):
            if event_record_identity(symbol, vendor) == res.record_digest:
                events[symbol][i] = row
                applied.append({"record_digest": res.record_digest,
                                "replacement_digest": res.replacement_digest,
                                "symbol": symbol, "kind": res.kind})
                matched = True
                break
        if not matched:
            errors.append(f"resolution {res.record_digest}: no matching flagged vendor row")
    return events, terminations, applied, errors


def _symbol_for(res, events: dict) -> str | None:
    for symbol, rows in events.items():
        for row in rows:
            if event_record_identity(symbol, row) == res.record_digest:
                return symbol
    return None