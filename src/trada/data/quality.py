"""Data-quality checks and resolutions (design C.2).

An error stops the backtest and blocks a session. A flag is an error until a
resolution clears it. The thresholds come from ``[data_quality]`` of the
registration; this module takes them as a value and never reads a file.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping

from trada.canonical import hash_canonical
from trada.data.bars import Bar, History
from trada.data.calendar import ExchangeCalendar
from trada.data.events import Dividend, Split, is_known_before_open

ZERO = Decimal(0)
ONE = Decimal(1)
# The risk-free proxy SHV fund inception (design B.1, A.9). The fetch requests SHV from
# this date and the cash-rate model uses rate 0 before it (R-6, A.9).
SHV_INCEPTION = date(2007, 1, 5)
# SHV's first trading session (addendum item 16). The required coverage starts here, not
# at the inception: the vendor has no bar before the first session. A separate constant
# from the inception, which the fetch request and the rate-0 convention still use.
SHV_FIRST_SESSION = date(2007, 1, 11)
# The registered broker fee document (A.4) lives on this host. A confirmation must not
# use the fee document as price evidence, whatever the copy hash (B2). Only the host is
# named here: the core package holds no URL and no network import. The full address is
# in trada_fetch.field_evidence; both gates bind this same host.
FEE_DOCUMENT_HOST = "files.alpaca.markets"
RESOLUTION_KINDS = frozenset({
    "confirm_reported_value", "supply_missing_fact", "correct_fact",
    "document_halt", "document_termination",
})
# A confirmation can clear only a flag of check 3, never an error (item 7). PR B also
# applies two data-changing kinds: supply_missing_fact fills one split notice (item 17)
# and correct_fact corrects one close (item 20). document_halt and document_termination
# stop the check; PR B applies neither.
_CONFIRM_CLEARABLE = frozenset({3})


@dataclass(frozen=True)
class QualityThresholds:
    return_flag: Decimal
    dividend_flag: Decimal
    equal_closes_flag: int
    split_factor_min: Decimal
    split_factor_max: Decimal
    adjustment_tolerance_event: Decimal
    adjustment_tolerance_year: Decimal
    adjustment_tolerance_full: Decimal


@dataclass(frozen=True)
class Resolution:
    kind: str
    record_digest: str
    independent_source: str
    reviewer: str
    replacement_digest: str
    author: str = ""
    # The structured independent source: exactly one URL, the only host authority (X1).
    # The free-text independent_source carries the date, digest and explanation; no host
    # check reads it. A confirmation with no source_url is refused.
    source_url: str = ""
    # A supply_missing_fact split notice (item 17) supplies only these fields. They are
    # empty for every other kind. ``quoted`` is the passage that must occur in the saved
    # copy. The notice date must be before the ex-date; check 11 then judges the row.
    announced_on: str = ""
    announcement_evidence_kind: str = ""
    announcement_time: str = ""
    quoted: str = ""
    # A correct_fact close correction (item 20) supplies the corrected close and a
    # second independent source on a different host. Empty for every other kind. The
    # first source uses source_url / independent_source / quoted above.
    corrected_close: str = ""
    source_url_2: str = ""
    independent_source_2: str = ""
    quoted_2: str = ""

    def valid(self) -> bool:
        return (self.kind in RESOLUTION_KINDS and bool(self.record_digest)
                and bool(self.independent_source) and bool(self.reviewer)
                and bool(self.replacement_digest) and self.reviewer != self.author)


class CorrectionError(ValueError):
    """A correction lacks evidence, applicability or a valid replacement."""


def verify_issuer_evidence(source_url: str, independent_source: str, acceptance_dir, *,
                           vendor_hosts: tuple[str, ...] = (), fee_sha256: str | None = None,
                           source_url_validator) -> dict[str, str]:
    """The independent source names a dated issuer document and a saved copy. Verify
    the date (not pending) and the SHA-256 of the saved copy under acceptance/ (R-4).
    The structured ``source_url`` holds exactly one URL; the shared validator parses it
    and refuses the data vendor (any adapter host or a subdomain) and the fee document,
    whatever the copy hash (ruling L-4, B2, X1). The free-text reference carries the date
    and digest; no host check reads it. Shared by the fetch path and the guard so both
    bind the same evidence."""
    import re
    from pathlib import Path
    from trada.canonical import sha256_hex
    acceptance_dir = Path(acceptance_dir)
    # The structured source_url is the only host authority. The shared validator (in
    # trada_fetch, injected) parses it with urllib.parse and refuses vendor/fee hosts.
    try:
        source_url_validator(source_url, vendor_hosts=vendor_hosts, fee_host=FEE_DOCUMENT_HOST)
    except CorrectionError:
        raise
    except Exception as exc:
        raise CorrectionError(str(exc))
    if not independent_source or independent_source.strip().lower() in {"vendor", "pending", "source pending"}:
        raise CorrectionError("the correction has no independent issuer evidence")
    dates = re.findall(r"\b(\d{4}-\d{2}-\d{2})\b", independent_source)
    if not dates:
        raise CorrectionError("the issuer evidence has no retrieval date")
    for d in dates:
        try:
            date.fromisoformat(d)
        except ValueError:
            raise CorrectionError("the issuer evidence date is invalid")
    shas = re.findall(r"sha256:([0-9a-f]{64})", independent_source)
    if not shas:
        raise CorrectionError("the issuer evidence has no saved-copy SHA-256")
    for sha in shas:
        if fee_sha256 is not None and sha == fee_sha256:
            raise CorrectionError("the issuer evidence is the fee document, not price evidence")
        copy = acceptance_dir / f"{sha}.txt"
        if not copy.is_file() or sha256_hex(copy.read_bytes()) != sha:
            raise CorrectionError("the issuer saved copy is missing or its digest differs")
    return {"date": dates[0], "sha256": shas[0]}


def _confirm_kind(issue: "QualityIssue") -> str | None:
    """The three confirmable observation types of items 7 and 13 (ruling L-4): a large
    move, a large dividend, or repeated equal closes. A no-eligible-price observation
    is not confirmable. A dividend binds its event row; the others bind the price bar."""
    if issue.detail.startswith("dividend above"):
        return "dividend"
    if issue.detail.startswith("close-to-close change") or "equal closes in a row" in issue.detail:
        return "bar"
    return None


_MONTH_NAMES = ("January", "February", "March", "April", "May", "June", "July",
                "August", "September", "October", "November", "December")


def _date_matches(text: str) -> list[tuple[int, int, date]]:
    """The calendar dates a passage states with their spans, in the forms the issuer
    documents use: ISO, 'May 25, 2005', '25 May 2005' and '05/25/2005'. Invalid dates
    are skipped."""
    import re
    months = {name: i for i, name in enumerate(_MONTH_NAMES, 1)}
    month = "(?:" + "|".join(_MONTH_NAMES) + ")"
    out: list[tuple[int, int, date]] = []

    def add(m, y, mo, d):
        try:
            out.append((m.start(), m.end(), date(int(y), int(mo), int(d))))
        except ValueError:
            pass

    for m in re.finditer(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b", text):
        y, mo, d = m.groups()
        add(m, y, mo, d)
    for m in re.finditer(rf"\b({month})\s+(\d{{1,2}}),?\s+(\d{{4}})\b", text):
        mo, d, y = m.groups()
        add(m, y, months[mo], d)
    for m in re.finditer(rf"\b(\d{{1,2}})\s+({month})\s+(\d{{4}})\b", text):
        d, mo, y = m.groups()
        add(m, y, months[mo], d)
    for m in re.finditer(r"\b(\d{1,2})/(\d{1,2})/(\d{4})\b", text):
        mo, d, y = m.groups()
        add(m, y, mo, d)
    return out


def _stated_dates(text: str) -> set[date]:
    """The calendar dates a passage states (see ``_date_matches``)."""
    return {d for _, _, d in _date_matches(text)}


def _quotation_date_complete(quoted: str, text: str) -> bool:
    """True when every date the quotation states is complete at its position in the saved
    copy (item 17): the character just before and just after the date in the copy must not
    extend its day, month or year. A quotation cut from a longer date, like '1 July 2008'
    inside '11 July 2008', is not complete and does not supply that notice date."""
    matches = _date_matches(quoted)
    if not matches:
        return False
    start = 0
    while True:
        k = text.find(quoted, start)
        if k < 0:
            break
        for i, j, _d in matches:
            before, after = k + i - 1, k + j
            if before >= 0 and (text[before].isalnum() or text[before] == "_"):
                return False
            if after < len(text) and (text[after].isalnum() or text[after] == "_"):
                return False
        start = k + 1
    return True


# A notice time must be US Eastern to compare with the exchange close (item 17). These
# markers identify Eastern; a time marked with any other zone is not the exchange's time.
_EASTERN_ZONES = ("et", "est", "edt", "eastern")
_OTHER_ZONES = ("pt", "pst", "pdt", "ct", "cst", "cdt", "mt", "mst", "mdt", "utc", "gmt")


def _quotation_notice_times(quoted: str) -> set:
    """The US Eastern clock times the quotation states (item 17). AM/PM is resolved
    ('4:30 PM' is 16:30). A time needs an Eastern zone indication, attached to it or
    stated elsewhere in the quotation; a time in another zone, or with no zone
    indication, is not a stated Eastern time. The caller refuses 0 or 2+ times and never
    reads a time from the rest of the saved copy."""
    import re
    from datetime import time
    zones = "|".join(sorted(_EASTERN_ZONES + _OTHER_ZONES, key=len, reverse=True))
    pattern = (r"\b(\d{1,2}):(\d{2})(?::(\d{2}))?"
               r"(?:\s*([ap])\.?\s*m\.?)?"
               r"(?:\s*(" + zones + r"))?\b")
    eastern_document = any(re.search(rf"\b{z}\b", quoted, re.IGNORECASE) for z in _EASTERN_ZONES)
    out = set()
    for h, minute, second, ap, zone in re.findall(pattern, quoted, re.IGNORECASE):
        hour = int(h)
        if ap and ap.lower() == "p" and hour < 12:
            hour += 12
        elif ap and ap.lower() == "a" and hour == 12:
            hour = 0
        z = zone.lower() if zone else ""
        if z in _OTHER_ZONES:
            continue
        if not z and not eastern_document:
            continue
        try:
            out.add(time(hour, int(minute), int(second) if second else 0))
        except ValueError:
            continue
    return out


def _comma_is_thousands(text: str, p: int) -> bool:
    """True when the comma at p joins digit groups of one number (a thousands separator),
    so a number ending at it is cut. False when it separates two numbers, as in a JSON
    array: a thousands comma is followed by exactly three digits and the number before it
    has no decimal point (item 20)."""
    q = p + 1
    n = 0
    while q < len(text) and text[q].isdigit():
        n += 1
        q += 1
    if n != 3:
        return False
    r = p - 1
    while r >= 0 and (text[r].isdigit() or text[r] == ","):
        r -= 1
    return not (r >= 0 and text[r] == "." and r - 1 >= 0 and text[r - 1].isdigit())


def _quotation_states_close(quoted: str, close: Decimal, text: str) -> bool:
    """True when the quotation states exactly one complete number equal to the entered
    close to the cent, and that number does not continue in the saved copy just outside
    the quotation (item 20). A date is not a price number. A prefix of a longer number is
    not the close: the characters before and after the number in the copy must not extend
    it (no digit, and no '.' joined to a digit). A comma joined to a digit extends the
    number only when it is a thousands separator inside one number; a comma that separates
    two numbers (a JSON array separator) ends the number. Sentence punctuation after the
    number (a final '.' or ',' not followed by a digit) is allowed. The caller refuses a
    quotation with 0 or 2+ numbers."""
    import re
    from decimal import InvalidOperation, ROUND_HALF_UP
    cent = Decimal("0.01")
    try:
        target = close.quantize(cent, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return False
    numbers = [m for m in re.finditer(
        r"\b\d{4}-\d{1,2}-\d{1,2}\b|(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?(?!\d|\.\d)", quoted)
        if "-" not in m.group(0)]
    if len(numbers) != 1:
        return False
    match = numbers[0]
    try:
        value = Decimal(match.group(0).replace(",", "")).quantize(cent, rounding=ROUND_HALF_UP)
    except InvalidOperation:
        return False
    if value != target:
        return False
    i, j = match.span()
    start = 0
    while True:
        k = text.find(quoted, start)
        if k < 0:
            break
        after, before = k + j, k + i - 1
        if after < len(text):
            c = text[after]
            if c.isdigit() or (c == "." and after + 1 < len(text) and text[after + 1].isdigit()):
                return False
            if (c == "," and after + 1 < len(text) and text[after + 1].isdigit()
                    and _comma_is_thousands(text, after)):
                return False
        if before >= 0:
            c = text[before]
            if c.isdigit() or (c == "." and before - 1 >= 0 and text[before - 1].isdigit()):
                return False
            if (c == "," and before - 1 >= 0 and text[before - 1].isdigit()
                    and _comma_is_thousands(text, before)):
                return False
        start = k + 1
    return True


def verify_confirmations(resolutions, report, history, acceptance_dir, *, cutoff,
                         vendor_hosts: tuple[str, ...] = (), fee_sha256: str | None = None,
                         source_url_validator):
    """Verify the committed confirmations (items 7, 13). Return (verified, errors).

    The only kind PR B applies is ``confirm_reported_value`` for an existing check-3
    flag of a confirmable observation type. Any other kind is an error and stops the
    check. A confirmation needs the symbol-aware affected-record digest, the replacement
    digest of the unchanged record (the event row for a dividend, the price bar otherwise),
    a structured ``source_url`` that is not the data vendor or the fee document, a verified
    saved copy and a real date, and a reviewer who is not the author. A confirmation that
    matches no flag has no effect; one that matches a flag but fails verification stops
    the check, so the flag stays blocking. Only verified confirmations are returned.
    """
    from trada.data.cache import (bar_to_row, bar_content_digest, event_content_digest,
                                  events_to_rows)
    flags = {i.record_digest: i for i in report.issues
             if i.is_flag and i.check in _CONFIRM_CLEARABLE}
    verified: list = []
    errors: list[str] = []
    for res in resolutions:
        if res.kind in ("supply_missing_fact", "correct_fact"):
            continue  # handled by verify_supplied_notices / verify_correct_facts (items 17, 20)
        if res.kind != "confirm_reported_value":
            errors.append(f"resolution {res.record_digest}: kind {res.kind!r} is not applied in PR B")
            continue
        issue = flags.get(res.record_digest)
        if issue is None:
            continue  # no matching check-3 flag: no effect (T43)
        if not res.valid():
            errors.append(f"resolution {res.record_digest}: the confirmation is incomplete")
            continue
        if issue.day is None or issue.day > cutoff:
            errors.append(f"resolution {res.record_digest}: a session after the cutoff")
            continue
        kind = _confirm_kind(issue)
        if kind is None:
            errors.append(f"resolution {res.record_digest}: this observation is not confirmable in PR B")
            continue
        try:
            verify_issuer_evidence(res.source_url, res.independent_source, acceptance_dir,
                                   vendor_hosts=vendor_hosts, fee_sha256=fee_sha256,
                                   source_url_validator=source_url_validator)
        except CorrectionError as exc:
            errors.append(f"resolution {res.record_digest}: {exc}")
            continue
        if kind == "dividend":
            # Bind the unchanged event row of the exact distribution that raised the
            # flag: its full event identity, including the payment date and every event
            # field (ruling L-4; review 8 / SME 7; X4 review 4 / SME 4). Two equal
            # distributions on one ex-date are distinct observations and need their own
            # confirmations.
            flagged_event = (issue.inputs or {}).get("event")
            day_divs = tuple(d for d in history.dividends.get(issue.symbol, ())
                             if events_to_rows((d,), (), ())[0] == flagged_event)
            if not day_divs or not any(
                    event_content_digest(events_to_rows((d,), (), ())) == res.replacement_digest
                    for d in day_divs):
                errors.append(f"resolution {res.record_digest}: replacement digest differs from the unchanged event row")
                continue
        else:
            bar = history.bar_on(issue.symbol, issue.day)
            if bar is None or bar_content_digest([bar_to_row(bar)]) != res.replacement_digest:
                errors.append(f"resolution {res.record_digest}: replacement digest differs from the unchanged record")
                continue
        verified.append(res)
    return tuple(verified), errors


def verify_supplied_notices(resolutions, report, history, acceptance_dir, *, cutoff,
                            vendor_hosts: tuple[str, ...] = (), fee_sha256: str | None = None,
                            source_url_validator):
    """Verify ``supply_missing_fact`` split notices (item 17). Return (verified, errors).

    Each applies only to the empty notice date of one split row that check 11 flags as not
    known before the open of its ex-date, identified by the symbol-aware affected-record
    digest. It supplies ``announced_on`` and the evidence kind (``date_only``, or
    ``date_time`` with a time) and nothing else: ex-date, ratio and settlement fields stay
    as delivered. It needs the registered fields, a structured ``source_url`` through the
    shared validator, a saved copy under acceptance/ with its SHA-256 and a quotation that
    occurs in the copy, a real retrieval date, and a reviewer who is not the author. The
    notice date must be before the ex-date. The replacement digest is the content digest
    of the completed event row. Any other use stops the check. The caller applies the
    verified notices and check 11 then judges the completed row (A.8 known-terms rule)."""
    from dataclasses import replace
    from datetime import time
    from pathlib import Path
    from trada.data.cache import event_content_digest, events_to_rows
    from trada.data.events import EVIDENCE_KINDS
    issues = {i.record_digest: i for i in report.issues
              if i.check == 11 and i.detail.startswith("split not known")}
    verified: list = []
    errors: list[str] = []
    for res in resolutions:
        if res.kind != "supply_missing_fact":
            continue
        issue = issues.get(res.record_digest)
        if issue is None:
            errors.append(f"resolution {res.record_digest}: no matching split-notice issue (check 11)")
            continue
        if not res.valid():
            errors.append(f"resolution {res.record_digest}: the supply is incomplete")
            continue
        if issue.day is None or issue.day > cutoff:
            errors.append(f"resolution {res.record_digest}: a session after the cutoff")
            continue
        flagged_row = (issue.inputs or {}).get("event")
        # The event row omits the symbol, so equal split terms across funds must not
        # match another fund's row: search only the flagged symbol's splits (item 17).
        matches = [(issue.symbol, sp) for sp in history.splits.get(issue.symbol, ())
                   if flagged_row is not None and events_to_rows((), (sp,), ())[0] == flagged_row]
        if not matches:
            errors.append(f"resolution {res.record_digest}: the flagged split row is not in the history")
            continue
        symbol, split = matches[0]
        if split.announced_on is not None:
            errors.append(f"resolution {res.record_digest}: the split already has a notice date")
            continue
        try:
            announced_on = date.fromisoformat(res.announced_on)
        except ValueError:
            errors.append(f"resolution {res.record_digest}: announced_on is not a real ISO date")
            continue
        kind = res.announcement_evidence_kind
        if kind not in EVIDENCE_KINDS:
            errors.append(f"resolution {res.record_digest}: announcement_evidence_kind must be date_only or date_time")
            continue
        announced_at = None
        if kind == "date_time":
            try:
                announced_at = time.fromisoformat(res.announcement_time)
            except ValueError:
                errors.append(f"resolution {res.record_digest}: announcement_time is not a real time")
                continue
        elif res.announcement_time:
            errors.append(f"resolution {res.record_digest}: a date_only notice carries no time")
            continue
        if announced_on >= split.ex_date:
            errors.append(f"resolution {res.record_digest}: the notice date is on or after the ex-date")
            continue
        try:
            info = verify_issuer_evidence(res.source_url, res.independent_source, acceptance_dir,
                                          vendor_hosts=vendor_hosts, fee_sha256=fee_sha256,
                                          source_url_validator=source_url_validator)
        except CorrectionError as exc:
            errors.append(f"resolution {res.record_digest}: {exc}")
            continue
        copy = Path(acceptance_dir) / f"{info['sha256']}.txt"
        text = copy.read_text("utf-8")
        if not res.quoted or res.quoted not in text:
            errors.append(f"resolution {res.record_digest}: the quotation is absent from the saved copy")
            continue
        # One fact per quotation (item 17): the quotation must state exactly one date,
        # the supplied notice date. A date_time notice needs exactly one US Eastern time
        # in the quotation itself; no time is read from the rest of the copy. A date-only
        # document gives date_only and no time; check 11 then judges the row by A.8.
        dates = _stated_dates(res.quoted)
        if len(dates) != 1:
            errors.append(f"resolution {res.record_digest}: the quotation must state exactly one date (it states {len(dates)})")
            continue
        if announced_on not in dates:
            errors.append(f"resolution {res.record_digest}: the quotation does not state the notice date {announced_on.isoformat()}")
            continue
        if not _quotation_date_complete(res.quoted, text):
            errors.append(f"resolution {res.record_digest}: the notice date is not complete at its position in the saved copy")
            continue
        if kind == "date_time":
            times = _quotation_notice_times(res.quoted)
            if len(times) != 1 or announced_at not in times:
                errors.append(f"resolution {res.record_digest}: the quotation must state exactly one US Eastern notice time {res.announcement_time}")
                continue
        completed = replace(split, announced_on=announced_on, evidence_kind=kind, announced_at=announced_at)
        completed_row = events_to_rows((), (completed,), ())[0]
        if event_content_digest([completed_row]) != res.replacement_digest:
            errors.append(f"resolution {res.record_digest}: replacement digest differs from the completed event row")
            continue
        verified.append((res, symbol, completed))
    return tuple(verified), errors


def apply_supplies(history, verified_supplies):
    """Return a new History with each verified split notice filled in (item 17). Only the
    notice fields change; ex-date, ratio and settlement fields stay as delivered."""
    from dataclasses import replace
    from trada.data.cache import events_to_rows
    if not verified_supplies:
        return history
    splits = {s: tuple(history.splits.get(s, ())) for s in history.symbols}
    for _res, symbol, completed in verified_supplies:
        delivered = replace(completed, announced_on=None, evidence_kind=None, announced_at=None)
        delivered_row = events_to_rows((), (delivered,), ())[0]
        rows = list(splits.get(symbol, ()))
        for idx, sp in enumerate(rows):
            if events_to_rows((), (sp,), ())[0] == delivered_row:
                rows[idx] = completed
                break
        splits[symbol] = tuple(rows)
    return History(calendar=history.calendar, start=history.start, bars=history.bars,
                   dividends=history.dividends, splits=splits, terminations=history.terminations)


def verify_correct_facts(resolutions, report, history, acceptance_dir, *, cutoff,
                         vendor_hosts: tuple[str, ...] = (), fee_sha256: str | None = None,
                         source_url_validator):
    """Verify ``correct_fact`` close corrections (item 20). Return (verified, errors).

    Each applies only to the ``close`` of one regular bar that carries a check-3
    large-move flag, identified by the symbol-aware affected-record digest. It needs two
    independent sources on different hosts, each with a structured ``source_url`` through
    the shared validator, a saved copy under acceptance/ with its SHA-256, a quotation
    that occurs in the copy and contains the corrected close, and a real retrieval date.
    Both sources must give the same corrected close to the cent. The corrected close must
    lie within the bar's low and high. It changes no other field. The replacement digest
    is the content digest of the corrected bar. Reviewer is not the author. The caller
    applies the correction, re-runs every check on the corrected rows, and the corrected
    bar counts as confirmed for check 3. Any other use of ``correct_fact`` stops the
    check."""
    from dataclasses import replace
    from decimal import Decimal, InvalidOperation
    from pathlib import Path
    from trada.data.cache import bar_to_row, bar_content_digest
    flags = {i.record_digest: i for i in report.issues
             if i.is_flag and i.check == 3 and i.detail.startswith("close-to-close change")}
    verified: list = []
    errors: list[str] = []
    for res in resolutions:
        if res.kind != "correct_fact":
            continue
        issue = flags.get(res.record_digest)
        if issue is None:
            errors.append(f"resolution {res.record_digest}: no matching check-3 large-move flag")
            continue
        if not res.valid():
            errors.append(f"resolution {res.record_digest}: the correction is incomplete")
            continue
        if issue.day is None or issue.day > cutoff:
            errors.append(f"resolution {res.record_digest}: a session after the cutoff")
            continue
        bar = history.bar_on(issue.symbol, issue.day)
        if bar is None or bar.bar_class != "regular" or bar.close is None:
            errors.append(f"resolution {res.record_digest}: the flagged record is not a regular bar")
            continue
        try:
            new_close = Decimal(res.corrected_close)
        except (InvalidOperation, ValueError):
            errors.append(f"resolution {res.record_digest}: corrected_close is not a decimal")
            continue
        if not new_close.is_finite() or new_close <= ZERO:
            errors.append(f"resolution {res.record_digest}: the corrected close must be positive")
            continue
        if bar.low is None or bar.high is None or not (bar.low <= new_close <= bar.high):
            errors.append(f"resolution {res.record_digest}: the corrected close is outside the bar's low and high")
            continue
        sources: list[dict] = []
        ok = True
        for url, ref, quoted in ((res.source_url, res.independent_source, res.quoted),
                                 (res.source_url_2, res.independent_source_2, res.quoted_2)):
            try:
                info = verify_issuer_evidence(url, ref, acceptance_dir, vendor_hosts=vendor_hosts,
                                              fee_sha256=fee_sha256,
                                              source_url_validator=source_url_validator)
                host = source_url_validator(url, vendor_hosts=vendor_hosts, fee_host=FEE_DOCUMENT_HOST)
            except CorrectionError as exc:
                errors.append(f"resolution {res.record_digest}: {exc}")
                ok = False
                break
            copy = Path(acceptance_dir) / f"{info['sha256']}.txt"
            text = copy.read_text("utf-8")
            if not quoted or quoted not in text:
                errors.append(f"resolution {res.record_digest}: the quotation is absent from the saved copy")
                ok = False
                break
            if not _quotation_states_close(quoted, new_close, text):
                errors.append(f"resolution {res.record_digest}: the quotation does not state the corrected close to the cent")
                ok = False
                break
            sources.append({"source_url": url, "host": host, "sha256": info["sha256"]})
        if not ok:
            continue
        if len(sources) != 2 or sources[0]["host"] == sources[1]["host"]:
            errors.append(f"resolution {res.record_digest}: two independent sources on different hosts are required")
            continue
        corrected = replace(bar, close=new_close)
        if bar_content_digest([bar_to_row(corrected)]) != res.replacement_digest:
            errors.append(f"resolution {res.record_digest}: replacement digest differs from the corrected bar")
            continue
        verified.append((res, issue.symbol, issue.day, corrected, bar.close, new_close, tuple(sources)))
    return tuple(verified), errors


def apply_corrections(history, verified_corrections):
    """Return a new History with each verified close correction applied (item 20). Only
    the close changes; every other bar field and all events stay as delivered."""
    if not verified_corrections:
        return history
    bars = {s: tuple(history.bars_of(s)) for s in history.symbols}
    for _res, symbol, day, corrected, _old, _new, _sources in verified_corrections:
        rows = list(bars.get(symbol, ()))
        for idx, b in enumerate(rows):
            if b.day == day:
                rows[idx] = corrected
                break
        bars[symbol] = tuple(rows)
    return History(calendar=history.calendar, start=history.start, bars=bars,
                   dividends=history.dividends, splits=history.splits, terminations=history.terminations)


def confirmed_correction_issues(unresolved, corrected_bars):
    """The corrected bar counts as confirmed for check 3 (item 20): drop its large-move
    flag from the unresolved issues. ``corrected_bars`` is an iterable of (symbol, day)
    pairs. Any other issue the corrected rows raise stays."""
    corrected_bars = set(corrected_bars)
    if not corrected_bars:
        return tuple(unresolved)
    return tuple(i for i in unresolved
                 if not (i.check == 3 and i.detail.startswith("close-to-close change")
                         and (i.symbol, i.day) in corrected_bars))


@dataclass(frozen=True)
class QualityIssue:
    check: int
    symbol: str
    day: date | None
    detail: str
    is_flag: bool
    record_digest: str
    # The flagged observation's inputs; a dividend confirmation binds to them (S5).
    inputs: Mapping[str, str] | None = None

    def to_data(self) -> dict[str, object]:
        return {"check": self.check, "symbol": self.symbol,
                "day": self.day.isoformat() if self.day else None,
                "detail": self.detail, "is_flag": self.is_flag,
                "record_digest": self.record_digest}


def _bar_content(bar: Bar) -> dict[str, str]:
    """The registered content of the affected bar record (C.2). The open takes part
    because it sets a simulated fill, so a changed open invalidates a confirmation."""
    return {"bar_class": bar.bar_class,
            "open": str(bar.open) if bar.open is not None else "",
            "high": str(bar.high) if bar.high is not None else "",
            "low": str(bar.low) if bar.low is not None else "",
            "close": str(bar.close) if bar.close is not None else ""}


def _digest(check: int, symbol: str, day: date | None, detail: str, inputs: object = None) -> str:
    return hash_canonical({"check": check, "symbol": symbol,
                           "day": day.isoformat() if day else None, "detail": detail,
                           "inputs": inputs})


def _issue(check: int, symbol: str, day: date | None, detail: str, *, is_flag: bool,
           inputs: object = None) -> QualityIssue:
    return QualityIssue(check, symbol, day, detail, is_flag,
                        _digest(check, symbol, day, detail, inputs), inputs)


@dataclass
class QualityReport:
    issues: tuple[QualityIssue, ...] = ()
    field_definitions_ok: bool = True
    unknown_distribution_count: int = 0

    def unresolved(self, resolutions: tuple[Resolution, ...] = ()) -> tuple[QualityIssue, ...]:
        # Only a verified confirm_reported_value clears a check-3 flag (item 7). The
        # caller passes only confirmations it has already verified; no other kind and
        # no error is ever cleared here.
        by_digest = {r.record_digest: r for r in resolutions if r.valid()}
        out: list[QualityIssue] = []
        for issue in self.issues:
            res = by_digest.get(issue.record_digest)
            if (res is not None and issue.is_flag and issue.check in _CONFIRM_CLEARABLE
                    and res.kind == "confirm_reported_value"):
                continue
            out.append(issue)
        return tuple(out)

    @property
    def ok(self) -> bool:
        return self.field_definitions_ok and not self.issues


def _check_coverage(history: History, calendar: ExchangeCalendar, required_start: date,
                    required_end: date, issues: list[QualityIssue],
                    required_symbols: tuple[str, ...] | None = None,
                    symbol_starts: Mapping[str, date] | None = None) -> None:
    symbols = required_symbols if required_symbols is not None else history.symbols
    for symbol in symbols:
        bars = history.bars_of(symbol)
        termination = history.terminations.get(symbol)
        end = termination.day if termination is not None else required_end
        start = symbol_starts.get(symbol, required_start) if symbol_starts else required_start
        if not bars:
            issues.append(_issue(1, symbol, start,
                                 "the registered instrument has no history", is_flag=False))
            continue
        expected = calendar.sessions_between(start, end)
        have = {b.day for b in bars}
        expected_set = set(expected)
        for day in expected:
            if day not in have:
                issues.append(_issue(1, symbol, day, "missing bar for a calendar session", is_flag=False))
        for bar in bars:
            if bar.day not in expected_set:
                issues.append(_issue(1, symbol, bar.day, "bar outside the required range", is_flag=False))
        if termination is None and bars[-1].day < required_end:
            issues.append(_issue(8, symbol, bars[-1].day,
                                 "bars end before the required end with no termination", is_flag=False))


def _check_bar_fields(symbol: str, bars: tuple[Bar, ...], issues: list[QualityIssue]) -> None:
    prev_day: date | None = None
    for bar in bars:
        if prev_day is not None and bar.day <= prev_day:
            issues.append(_issue(2, symbol, bar.day, "dates must increase with no duplicate", is_flag=False))
        prev_day = bar.day
        if bar.bar_class == "regular":
            for name in ("open", "high", "low", "close"):
                value = getattr(bar, name)
                if value is None or not value > ZERO:
                    issues.append(_issue(2, symbol, bar.day, f"regular bar needs {name} > 0", is_flag=False))
            if bar.open is not None and bar.close is not None and bar.high is not None and bar.low is not None:
                if not bar.low <= bar.open <= bar.high or not bar.low <= bar.close <= bar.high:
                    issues.append(_issue(2, symbol, bar.day, "low <= open, close <= high", is_flag=False))
        if bar.volume is not None and bar.volume < ZERO:
            issues.append(_issue(2, symbol, bar.day, "volume must be >= 0", is_flag=False))
        if bar.bar_class == "no_eligible_price":
            # Volume with no eligible open is a quality flag (C.2, T39, R9/S10).
            issues.append(_issue(3, symbol, bar.day,
                                 "no eligible price with positive volume", is_flag=True,
                                 inputs={**_bar_content(bar), "volume": str(bar.volume)}))


def _check_flags(symbol: str, bars: tuple[Bar, ...], dividends: tuple[Dividend, ...],
                 splits: tuple[Split, ...], th: QualityThresholds,
                 issues: list[QualityIssue]) -> None:
    from trada.data.events import split_factor_on
    closes: list[Decimal] = []
    equal_run = 0
    prev_close: Decimal | None = None
    for bar in bars:
        if bar.close is None:
            continue
        close = bar.close
        if prev_close is not None and prev_close > ZERO:
            factor = split_factor_on(splits, bar.day)
            change = abs(factor * close / prev_close - ONE)
            if change > th.return_flag:
                issues.append(_issue(3, symbol, bar.day,
                                     f"close-to-close change {change} above {th.return_flag}", is_flag=True,
                                     inputs={**_bar_content(bar), "prev_close": str(prev_close)}))
        if prev_close is not None and close == prev_close:
            equal_run += 1
            if equal_run >= th.equal_closes_flag:
                issues.append(_issue(3, symbol, bar.day,
                                     f"{equal_run} equal closes in a row", is_flag=True,
                                     inputs={**_bar_content(bar), "run": equal_run}))
        else:
            equal_run = 1
        for div in dividends:
            if div.ex_date == bar.day and prev_close is not None and prev_close > ZERO:
                if div.amount > th.dividend_flag * prev_close:
                    # The flagged observation carries the full event identity (payment
                    # date and every event field), so two equal distributions on one
                    # ex-date are distinct observations (X4, review 4 / SME 4).
                    from trada.data.cache import events_to_rows
                    event_row = events_to_rows((div,), (), ())[0]
                    issues.append(_issue(3, symbol, bar.day,
                                         f"dividend above {th.dividend_flag} of the close before", is_flag=True,
                                         inputs={**_bar_content(bar), "amount": str(div.amount),
                                                 "prev_close": str(prev_close), "event": event_row}))
        closes.append(close)
        prev_close = close


def _check_events(symbol: str, dividends: tuple[Dividend, ...], splits: tuple[Split, ...],
                  th: QualityThresholds, issues: list[QualityIssue]) -> None:
    for split in splits:
        factor = split.factor
        if not factor > ZERO or factor < th.split_factor_min or factor > th.split_factor_max:
            issues.append(_issue(4, symbol, split.ex_date,
                                 f"split factor {factor} outside the allowed range", is_flag=False))
        if split.new is None or split.old is None:
            issues.append(_issue(5, symbol, split.ex_date, "split needs both numbers", is_flag=False))
    for div in dividends:
        if div.amount < ZERO:
            issues.append(_issue(4, symbol, div.ex_date, "negative distribution is rejected", is_flag=False))
        if div.pay_date is None:
            issues.append(_issue(5, symbol, div.ex_date, "dividend needs a pay date", is_flag=False))
        if div.amount is None:
            issues.append(_issue(5, symbol, div.ex_date, "dividend needs an amount", is_flag=False))


def _check_adjustment(symbol: str, bars: tuple[Bar, ...], dividends: tuple[Dividend, ...],
                      splits: tuple[Split, ...], th: QualityThresholds,
                      issues: list[QualityIssue]) -> None:
    """Checks 6 and 7: our event handling agrees with the vendor's adjusted series."""
    from trada.data.events import distribution_per_old_share, split_factor_on
    event_days = {d.ex_date for d in dividends} | {s.ex_date for s in splits}
    # Each event comparison needs the event-day bar and its prior valid close, both
    # with a vendor adjusted close. Dropping the affected bar must not let the event
    # pass unchecked (R12, re-review blocker 4).
    valid = [b for b in bars if b.close is not None]
    for i, bar in enumerate(valid):
        if bar.day in event_days:
            prior = valid[i - 1] if i > 0 else None
            if bar.vendor_adj_close is None or prior is None or prior.vendor_adj_close is None:
                issues.append(_issue(6, symbol, bar.day,
                                     "missing vendor adjusted close for the event comparison",
                                     is_flag=False))
    # An event on a no-trade day has no close to compare. The check must not silently
    # pass it: the vendor adjustment evidence is missing for that event (F-1).
    by_day = {b.day: b for b in bars}
    for day in sorted(event_days):
        bar = by_day.get(day)
        if bar is None or bar.close is None:
            issues.append(_issue(6, symbol, day,
                                 "missing vendor adjusted close for the event comparison",
                                 is_flag=False))
    if len(valid) < 2:
        # The required adjusted series is absent: with events present the check
        # cannot silently pass (S14).
        if (dividends or splits) and not any(b.vendor_adj_close is not None for b in bars):
            issues.append(_issue(6, symbol, None,
                                 "missing vendor adjusted series for the adjustment check", is_flag=False))
        return
    # Build a forward adjusted close from the raw data and the events over every valid
    # close, so the period endpoints are the actual first and last valid closes (L-3).
    adj: list[Decimal] = [valid[0].close]
    for prev, bar in zip(valid, valid[1:]):
        factor = split_factor_on(splits, bar.day)
        dist = distribution_per_old_share(dividends, splits, bar.day)
        adj.append(adj[-1] * (factor * bar.close + dist) / prev.close)
    for i in range(1, len(valid)):
        bar = valid[i]
        if (bar.day in event_days and bar.vendor_adj_close is not None
                and valid[i - 1].vendor_adj_close is not None):
            # Both event references must be finite and positive before division: two
            # negative closes give a positive ratio and must not pass (X4, SME 5).
            refs = (bar.vendor_adj_close, valid[i - 1].vendor_adj_close)
            if any(not r.is_finite() or r <= ZERO for r in refs):
                issues.append(_issue(6, symbol, bar.day,
                                     "vendor adjusted close on the event date and the session before must be finite and positive",
                                     is_flag=False))
                continue
            ours = adj[i] / adj[i - 1]
            vendor = bar.vendor_adj_close / valid[i - 1].vendor_adj_close
            if abs(ours - vendor) > th.adjustment_tolerance_event:
                issues.append(_issue(6, symbol, bar.day,
                                     "local adjustment differs from the vendor", is_flag=False))
    # Period checks: each calendar year and the full range. Each comparison needs a
    # usable vendor reference at the FIRST and the LAST valid close of the period. A
    # missing reference is an error, not a silent pass (ruling L-3, review 3 / SME 3).
    def period_error(days: tuple[date, ...], tol: Decimal, label: str) -> None:
        idx = [i for i, b in enumerate(valid) if b.day in days]
        if not idx:
            return
        first, last = idx[0], idx[-1]
        refs = (valid[first].vendor_adj_close, valid[last].vendor_adj_close)
        if any(r is None for r in refs):
            issues.append(_issue(7, symbol, valid[last].day,
                                 f"{label}: missing vendor adjusted close at the period boundary",
                                 is_flag=False))
            return
        # A reference must be finite and positive before division: two negative
        # closes give a positive ratio and must not pass (review 10 / SME 8).
        if any(not r.is_finite() or r <= ZERO for r in refs):
            issues.append(_issue(7, symbol, valid[last].day,
                                 f"{label}: vendor adjusted close at the period boundary must be finite and positive",
                                 is_flag=False))
            return
        if first == last:
            return
        ours = adj[last] / adj[first]
        vendor = refs[1] / refs[0]
        if abs(ours - vendor) > tol:
            issues.append(_issue(7, symbol, valid[last].day,
                                 f"{label} adjustment differs from the vendor", is_flag=False))
    years = sorted({b.day.year for b in valid})
    for year in years:
        period_error(tuple(b.day for b in valid if b.day.year == year),
                     th.adjustment_tolerance_year, f"year {year}")
    period_error(tuple(b.day for b in valid), th.adjustment_tolerance_full, "full range")


def run_quality_checks(history: History, thresholds: QualityThresholds, *,
                       required_start: date, required_end: date,
                       field_definitions_ok: bool = True,
                       known_through: date | None = None,
                       required_symbols: tuple[str, ...] | None = None,
                       symbol_starts: Mapping[str, date] | None = None,
                       notice_check: bool = False) -> QualityReport:
    """Run the checks of C.2. ``required_symbols`` enforces the registered universe
    (R13/S14); ``symbol_starts`` gives a series its own applicable start (R-6, SHV).
    ``notice_check`` runs check 11 at each visible event's own decision session, the
    session before its ex-date (R-7). ``known_through`` is the legacy single cutoff."""
    issues: list[QualityIssue] = []
    _check_coverage(history, history.calendar, required_start, required_end, issues,
                    required_symbols, symbol_starts)
    unknown = 0
    for symbol in history.symbols:
        bars = history.bars_of(symbol)
        divs = history.dividends.get(symbol, ())
        spl = history.splits.get(symbol, ())
        _check_bar_fields(symbol, bars, issues)
        _check_flags(symbol, bars, divs, spl, thresholds, issues)
        _check_events(symbol, divs, spl, thresholds, issues)
        _check_adjustment(symbol, bars, divs, spl, thresholds, issues)
        if notice_check:
            from trada.data.cache import events_to_rows
            for split in spl:
                if split.ex_date > required_end:
                    continue
                d = history.calendar.session_before(split.ex_date)
                if d is None:
                    continue
                # The affected record is the exact split row (item 17): the inputs bind
                # the symbol-aware record digest to one row, so two splits on one ex-date
                # are distinct observations.
                event_row = events_to_rows((), (split,), ())[0]
                # Use the actual exchange close of the decision session, early closes
                # included, exactly as the engine does (review 8 / SME 9).
                if not is_known_before_open(split.announced_on, split.evidence_kind, d,
                                            split.announced_at, history.calendar.close_time(d)):
                    issues.append(_issue(11, symbol, split.ex_date,
                                         "split not known before the open of its ex-date", is_flag=False,
                                         inputs={"event": event_row}))
                # A documented settlement with no notice date stops the engine (Q-A).
                # PR B has no correction to supply it, so it stops the snapshot (item 15).
                if split.has_documented_settlement and split.cash_in_lieu_announced_on is None:
                    issues.append(_issue(11, symbol, split.ex_date,
                                         "cash-in-lieu settlement has no notice date", is_flag=False,
                                         inputs={"event": event_row}))
            for div in divs:
                if div.ex_date > required_end:
                    continue
                d = history.calendar.session_before(div.ex_date)
                if d is not None and not is_known_before_open(
                        div.announced_on, div.evidence_kind, d, div.announced_at,
                        history.calendar.close_time(d)):
                    unknown += 1
        elif known_through is not None:
            for split in spl:
                if split.ex_date > known_through and not is_known_before_open(
                        split.announced_on, split.evidence_kind, known_through):
                    issues.append(_issue(11, symbol, split.ex_date,
                                         "split not known before the open of its ex-date", is_flag=False))
            for div in divs:
                if not is_known_before_open(div.announced_on, div.evidence_kind, known_through):
                    unknown += 1
    if notice_check:
        # Terminations are removed from the PR B data path; a missing history stops the
        # run instead. Any termination row is an unsupported visible action (item 15).
        for symbol, term in history.terminations.items():
            issues.append(_issue(8, symbol, term.day,
                                 "a termination is not supported in the PR B data path", is_flag=False))
    return QualityReport(tuple(issues), field_definitions_ok, unknown)