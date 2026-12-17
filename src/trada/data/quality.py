"""Data-quality checks and resolutions (design C.2).

An error stops the backtest and blocks a session. A flag is an error until a
resolution clears it. The thresholds come from ``[data_quality]`` of the
registration; this module takes them as a value and never reads a file.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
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
    # Schema 8 (draft 1.4, items 26 and 27). The entry states the observation it resolves:
    # the symbol, the session and the field. A check-12 confirmation states the share
    # multiplier. The public file holds no quotation and no price: quotation_sha256 binds
    # the private quotation file under <research>/acceptance/.
    symbol: str = ""
    session: str = ""
    field: str = ""
    share_multiplier: str = ""
    quotation_sha256: str = ""

    def valid(self) -> bool:
        return (self.kind in RESOLUTION_KINDS and bool(self.record_digest)
                and bool(self.independent_source) and bool(self.reviewer)
                and bool(self.replacement_digest) and self.reviewer != self.author)


class CorrectionError(ValueError):
    """A correction lacks evidence, applicability or a valid replacement."""


def entry_digest(res: "Resolution") -> str:
    """The digest of the full committed entry (draft 1.5, ``applied``). It binds every
    public field, with the reviewer, the evidence and ``quotation_sha256``, so a changed
    private file with its new public hash gives another entry digest (criterion 16)."""
    from dataclasses import asdict
    return hash_canonical(asdict(res))


# --- the private quotation file (design items 27 and 28, draft 1.4 rules 7 and 10) -----

QUOTATION_SCHEMA = "trada/quotation/1"
_CENT = Decimal("0.01")


def to_cent(value: Decimal) -> Decimal:
    """The 1 rounding rule for prices compared to the cent: half-up, the same for a
    confirmation and a correction (PR #11 SME round 1, finding 11). It never depends on
    the active decimal context."""
    from decimal import ROUND_HALF_UP
    return value.quantize(_CENT, rounding=ROUND_HALF_UP)


def parse_report_price(text: str) -> Decimal:
    """Keep the delivered scale within the 28 digits used by the quality checks."""
    if not re.fullmatch(r"(?:0|[1-9][0-9]{0,9})(?:\.[0-9]{1,18})?", text):
        raise ValueError("invalid price form")
    price = Decimal(text)
    if price <= ZERO:
        raise ValueError("expected a positive price")
    return price


def check_report_price(value: Decimal) -> Decimal:
    """Verify a Decimal fits the report Price form before fixed-point formatting."""
    if not value.is_finite() or value <= ZERO:
        raise ValueError("expected a positive price")
    if value.adjusted() > 9 or value.as_tuple().exponent < -18:
        raise ValueError("price outside the report precision")
    return parse_report_price(format(value, "f"))


_PRICE_FIELDS = ("open", "high", "low", "close", "volume")
_FIELD_TERMS = {"open": ("open", "opening"), "high": ("high",), "low": ("low",),
                "close": ("close", "closing"), "volume": ("volume",)}
_ADJUSTED_TERMS = ("adj", "adjusted", "adjclose")
# A notice heading must name the notice and no other document (item 28, design item 30):
# a quoted prospectus date cannot prove a split notice date.
_NOTICE_TERMS = ("split", "supplement", "notice", "announce", "announces", "announced",
                 "announcement", "release")
_OTHER_DOCUMENT_TERMS = ("prospectus", "report", "statement", "sai", "factsheet", "fact",
                         "filing", "registration", "proxy", "annual", "semi")
# Dates of other events that a notice states next to its own date (PR #11 review round 1):
# the record date and the payable date are not the notice date.
_OTHER_EVENT_TERMS = ("record", "payable", "payment", "effective", "ex")


def _words(text: str) -> list[str]:
    import re
    # Split camelCase keys such as adjClose before the words are compared.
    text = re.sub(r"([a-z])([A-Z])", r"\1 \2", text)
    return re.findall(r"[a-z]+", text.lower())


def named_price_fields(text: str) -> set[str]:
    """The price fields a label or a quotation names (item 28). An adjusted close is its
    own field: "Adj Close" names ``adjusted_close``, not ``close``."""
    words = _words(text)
    out: set[str] = set()
    adjusted = any(w in _ADJUSTED_TERMS for w in words)
    if adjusted:
        out.add("adjusted_close")
    for name, terms in _FIELD_TERMS.items():
        if name == "close" and adjusted:
            continue
        if any(w in terms for w in words):
            out.add(name)
    return out


def load_quotation_file(acceptance_dir, sha: str, *, finding_digest: str) -> dict:
    """Read 1 private quotation file (item 27). The file is ``<sha>.json`` below the
    acceptance folder, named by its SHA-256 as a saved copy is. The verifier checks the
    SHA-256 of the file and that its finding digest equals the entry; then the caller reads
    the quotations from it. Raise CorrectionError on any difference."""
    import json
    import re
    from pathlib import Path
    from trada.canonical import sha256_hex
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{64}", sha):
        raise CorrectionError("quotation_sha256 must name 1 private quotation file by its SHA-256")
    path = Path(acceptance_dir) / f"{sha}.json"
    try:
        raw = path.read_bytes()
    except OSError:
        raise CorrectionError("the private quotation file is missing")
    if sha256_hex(raw) != sha:
        raise CorrectionError("the private quotation file digest differs from quotation_sha256")
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise CorrectionError("the private quotation file is not JSON")
    if not isinstance(doc, dict) or doc.get("schema") != QUOTATION_SCHEMA:
        raise CorrectionError(f"the private quotation file schema must be {QUOTATION_SCHEMA!r}")
    if doc.get("finding_digest") != finding_digest:
        raise CorrectionError("the private quotation file names another finding digest")
    return doc


def _check_cell_record(cell, field: str, text: str) -> None:
    """The record of the quoted cell (item 28, criteria 1 and 2): the column header or
    the key of the cell, or for a filing the heading and the period. The record must occur
    in the saved copy, and it must name exactly the field of the finding. A record that
    names another price field, such as a High cell for a Close, is refused."""
    if not isinstance(cell, dict):
        raise CorrectionError("the quotation has no record of the quoted cell (column header, key or filing heading)")
    kind = cell.get("kind")
    if kind in ("column_header", "key"):
        if set(cell) != {"kind", "label"}:
            raise CorrectionError("a column header or key record holds exactly kind and label")
        label = cell.get("label")
    elif kind == "filing":
        if set(cell) != {"kind", "heading", "period"}:
            raise CorrectionError("a filing record holds exactly kind, heading and period")
        label = cell.get("heading")
        period = cell.get("period")
        if not isinstance(period, str) or not period.strip() or period not in text:
            raise CorrectionError("the filing period of the quoted cell is absent from the saved copy")
    else:
        raise CorrectionError("the quotation has no record of the quoted cell (column header, key or filing heading)")
    if not isinstance(label, str) or not label.strip() or label not in text:
        raise CorrectionError("the recorded header of the quoted cell is absent from the saved copy")
    named = named_price_fields(label)
    if named != {field}:
        raise CorrectionError(f"the recorded header {label!r} does not name the field {field} "
                              f"(it names {sorted(named) or 'no price field'})")


def _check_attestation(doc: dict, res: "Resolution", field: str, multiplier: Decimal) -> None:
    """The independent reviewer attests the field and the share basis, with the multiplier
    (item 28, criterion 4). A multiplier other than 1 needs an attested share basis."""
    att = doc.get("attestation")
    if not isinstance(att, dict) or set(att) != {"reviewer", "field", "share_basis", "share_multiplier"}:
        raise CorrectionError("the private quotation file has no reviewer attestation of the field and the share basis")
    if att.get("reviewer") != res.reviewer or not res.reviewer or res.reviewer == res.author:
        raise CorrectionError("the attestation is not by the independent reviewer of the entry")
    if att.get("field") != field:
        raise CorrectionError("the attestation names another field")
    try:
        attested = Decimal(str(att.get("share_multiplier")))
    except Exception:
        raise CorrectionError("the attested share multiplier is not a decimal")
    if attested != multiplier:
        raise CorrectionError("the attested share multiplier differs from the entry")
    basis = att.get("share_basis")
    if not isinstance(basis, str) or not basis.strip():
        raise CorrectionError("the attestation states no share basis"
                              + (" for a multiplier other than 1" if multiplier != 1 else ""))


def _quoted_price(quotation, field: str, acceptance_dir, copy_sha: str) -> Decimal:
    """1 price quotation of a private file: it names the verified saved copy, it occurs in
    that copy, its cell record names the field, it names no other price field, and it
    states exactly 1 complete number (draft 1.4, rule 7). Return that number."""
    from pathlib import Path
    if not isinstance(quotation, dict) or set(quotation) != {"copy_sha256", "quoted", "cell"}:
        raise CorrectionError("a quotation holds exactly copy_sha256, quoted and cell")
    if quotation["copy_sha256"] != copy_sha:
        raise CorrectionError("the quotation names another saved copy than its source")
    text = (Path(acceptance_dir) / f"{copy_sha}.txt").read_text("utf-8")
    quoted = quotation["quoted"]
    if not isinstance(quoted, str) or not quoted or quoted not in text:
        raise CorrectionError("the quotation is absent from the saved copy")
    _check_cell_record(quotation["cell"], field, text)
    other = named_price_fields(quoted) - {field}
    if other:
        raise CorrectionError(f"the quotation names another price field ({', '.join(sorted(other))})")
    value = quotation_number(quoted, text)
    if value is None:
        raise CorrectionError("the quotation must state exactly 1 complete number")
    return value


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
    documents use: ISO, 'May 25, 2005', '25 May 2005' and '05/25/2005'. A day can carry
    an ordinal suffix: 'July 24th, 2009' and '24th July 2009'. Invalid dates are skipped."""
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
    for m in re.finditer(rf"\b({month})\s+(\d{{1,2}})(?:st|nd|rd|th)?,?\s+(\d{{4}})\b", text):
        mo, d, y = m.groups()
        add(m, y, months[mo], d)
    for m in re.finditer(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+({month})\s+(\d{{4}})\b", text):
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
_OTHER_ZONES = ("pt", "pst", "pdt", "ct", "cst", "cdt", "mt", "mst", "mdt", "utc", "gmt",
                "pacific", "central", "mountain")


_CLOCK_ZONES = "|".join(sorted(_EASTERN_ZONES + _OTHER_ZONES, key=len, reverse=True))
_CLOCK_RE = (r"(?<![\d:])(\d{1,2}):(\d{2})(?::(\d{2}))?"
             r"(?:\s*([ap])\.?\s*m\.?)?"
             r"(?:\s*(" + _CLOCK_ZONES + r"))?\b")
# What can continue a clock time in the copy: a digit, a colon, an AM/PM marker or a zone.
_CLOCK_CONTINUES = r"(?:[\d:]|\s*(?:[ap]\.?\s*m\b|[ap]\.(?:\s|$)|(?:" + _CLOCK_ZONES + r")\b))"


def _quotation_clock_times(quoted: str) -> list[tuple]:
    """Every clock time the quotation states, in any zone or none, with its span:
    (start, end, hour, minute, second, zone). AM/PM is resolved ('4:30 PM' is 16:30)."""
    import re
    out = []
    for m in re.finditer(_CLOCK_RE, quoted, re.IGNORECASE):
        h, minute, second, ap, zone = m.groups()
        hour = int(h)
        if ap and ap.lower() == "p" and hour < 12:
            hour += 12
        elif ap and ap.lower() == "a" and hour == 12:
            hour = 0
        out.append((m.start(), m.end(), hour, int(minute), int(second) if second else 0,
                    zone.lower() if zone else ""))
    return out


def _quotation_notice_times(quoted: str) -> set:
    """The US Eastern clock times the quotation states (item 17). A time needs an Eastern
    zone indication, attached to it or stated elsewhere in the quotation; a time in another
    zone, or with no zone indication, is not a stated Eastern time. The caller counts all
    clock times first (``_quotation_clock_times``): a time in another zone is not dropped
    before the count (PR #9 round 3, follow-up 4)."""
    import re
    from datetime import time
    eastern_document = any(re.search(rf"\b{z}\b", quoted, re.IGNORECASE) for z in _EASTERN_ZONES)
    out = set()
    for _i, _j, hour, minute, second, z in _quotation_clock_times(quoted):
        if z in _OTHER_ZONES:
            continue
        if not z and not eastern_document:
            continue
        try:
            out.add(time(hour, minute, second))
        except ValueError:
            continue
    return out


def _quotation_clocks_complete(quoted: str, text: str) -> bool:
    """True when every clock time of the quotation is complete at its position in the
    saved copy: the copy does not continue it just before or just after the quotation with
    a digit, a colon, an AM/PM marker or a zone. A quotation that ends at '4:30' while the
    copy continues with ' PM' does not state 04:30 (PR #9 round 3, follow-up 4)."""
    import re
    clocks = _quotation_clock_times(quoted)
    start = 0
    while True:
        k = text.find(quoted, start)
        if k < 0:
            break
        start = k + 1
        for i, j, *_ in clocks:
            before = k + i - 1
            if before >= 0 and (text[before].isdigit() or text[before] == ":"):
                return False
            if j == len(quoted) and re.match(_CLOCK_CONTINUES, text[k + j:], re.IGNORECASE):
                return False
    return True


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


_NUMBER_RE = r"\b\d{4}-\d{1,2}-\d{1,2}\b|(?<![\d.])\d+(?:,\d{3})*(?:\.\d+)?(?!\d|\.\d)"
_PLAIN_NUMBER_RE = r"\b\d{4}-\d{1,2}-\d{1,2}\b|(?<![\d.])\d+(?:\.\d+)?(?!\d|\.\d)"


def _in_json_array(text: str, i: int, j: int) -> bool:
    """True when text[i:j] lies inside 1 JSON array of numbers, such as
    ``[19.299999237060547,23.34000015258789]``. In valid JSON a comma always separates 2
    values, so it never groups thousands (review of PR #9 at 73c21d3, follow-up)."""
    import json
    left = text.rfind("[", 0, i + 1)
    if left < 0:
        return False
    right = text.find("]", left + 1)
    if right < 0 or right + 1 < j:
        return False
    inner = text[left + 1:right]
    if "[" in inner or "]" in inner:
        return False
    try:
        values = json.loads(text[left:right + 1])
    except ValueError:
        return False
    return (isinstance(values, list) and bool(values)
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values))


def quotation_number(quoted: str, text: str) -> Decimal | None:
    """The 1 complete number the quotation states, or None (items 20 and 27). A date is
    not a price number. A prefix of a longer number is not the number: the characters
    before and after the number in the copy must not extend it (no digit, and no '.'
    joined to a digit). A comma joined to a digit extends the number only when it is a
    thousands separator inside 1 number; a comma that separates 2 numbers ends it. Inside
    a JSON array of numbers a comma always separates 2 numbers, so ``[99,100.25]`` states
    the 2 numbers 99 and 100.25, never 99100.25. Sentence punctuation after the number (a
    final '.' or ',' not followed by a digit) is allowed. Every occurrence of the quotation
    in the copy must give the same 1 number; 0 or 2+ numbers give None."""
    import re
    from decimal import InvalidOperation
    found: Decimal | None = None
    start = 0
    occurrences = 0
    while True:
        k = text.find(quoted, start)
        if k < 0:
            break
        occurrences += 1
        start = k + 1
        json_array = _in_json_array(text, k, k + len(quoted))
        pattern = _PLAIN_NUMBER_RE if json_array else _NUMBER_RE
        numbers = [m for m in re.finditer(pattern, quoted) if "-" not in m.group(0)]
        if len(numbers) != 1:
            return None
        match = numbers[0]
        try:
            value = Decimal(match.group(0).replace(",", ""))
        except InvalidOperation:
            return None
        i, j = match.span()
        after, before = k + j, k + i - 1
        if after < len(text):
            c = text[after]
            if c.isdigit() or (c == "." and after + 1 < len(text) and text[after + 1].isdigit()):
                return None
            if (not json_array and c == "," and after + 1 < len(text) and text[after + 1].isdigit()
                    and _comma_is_thousands(text, after)):
                return None
        if before >= 0:
            c = text[before]
            if c.isdigit() or (c == "." and before - 1 >= 0 and text[before - 1].isdigit()):
                return None
            if (not json_array and c == "," and before - 1 >= 0 and text[before - 1].isdigit()
                    and _comma_is_thousands(text, before)):
                return None
        if found is not None and value != found:
            return None
        found = value
    return found if occurrences else None


def _quotation_states_close(quoted: str, close: Decimal, text: str) -> bool:
    """True when the quotation states exactly one complete number equal to the entered
    close to the cent (item 20; see ``quotation_number``). The caller refuses a quotation
    with 0 or 2+ numbers."""
    from decimal import InvalidOperation, ROUND_HALF_UP
    value = quotation_number(quoted, text)
    if value is None:
        return False
    try:
        return (value.quantize(_CENT, rounding=ROUND_HALF_UP)
                == close.quantize(_CENT, rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return False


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


def _check_stated_observation(res: "Resolution", issue: "QualityIssue", field: str) -> str | None:
    """The entry states the symbol, the session and the field of its finding (draft 1.4,
    rule 3). Return the reason of a difference, else None."""
    if res.symbol != issue.symbol:
        return "the stated symbol differs from the finding"
    if issue.day is None or res.session != issue.day.isoformat():
        return "the stated session differs from the finding"
    if res.field != field:
        return "the stated field differs from the finding"
    return None


def duplicate_entry_errors(resolutions) -> tuple[set[str], list[str]]:
    """One finding, one entry (draft 1.4, rule 4): 2 entries that name the same raw finding
    are both refused. Return the refused record digests and the errors."""
    from collections import Counter
    counts = Counter(r.record_digest for r in resolutions)
    refused = {d for d, n in counts.items() if n > 1}
    return refused, [f"resolution {d}: {counts[d]} entries name this finding; both are refused"
                     for d in sorted(refused)]


def verify_second_source_confirmations(resolutions, report, history, acceptance_dir, *, cutoff,
                                       vendor_hosts: tuple[str, ...] = (),
                                       second_source_hosts: tuple[str, ...] = (),
                                       fee_sha256: str | None = None, source_url_validator):
    """Verify ``confirm_reported_value`` entries for check-12 findings (draft 1.4, rules
    1 to 8; items 26(d), 27 and 28). Return (verified, errors); each verified item is
    (resolution, finding).

    A confirmation names the raw finding digest in ``record_digest`` and states its symbol,
    session and field. ``replacement_digest`` equals the content digest of the delivered
    bar, taken from the symbol of the finding. The structured source is not the vendor, not
    the second source and not the fee document, or a subdomain of one. A reviewer who is
    not the author attests the field and the share basis in the private quotation file.
    The file binds 1 quotation of the verified saved copy: the cell record names the field,
    the quotation names no other price field, it states exactly 1 complete number, and that
    number times the share multiplier equals the delivered value to the cent. It clears a
    ``price_gap`` or a ``missing_kibot_bar`` finding; a ``vendor_bar_without_price``
    finding has no delivered value, so no confirmation clears it. A confirmation that
    names no check-12 finding is left to the other verifiers."""
    from decimal import InvalidOperation, ROUND_HALF_UP
    from trada.data.cache import bar_content_digest, bar_to_row
    findings = {i.record_digest: i for i in report.issues if i.check == CHECK_SECOND_SOURCE}
    excluded = tuple(vendor_hosts) + tuple(second_source_hosts)
    verified: list = []
    errors: list[str] = []
    for res in resolutions:
        if res.kind != "confirm_reported_value":
            continue
        issue = findings.get(res.record_digest)
        if issue is None:
            continue
        rd = res.record_digest
        inputs = issue.inputs or {}
        field, reason = inputs.get("field"), inputs.get("reason")
        if reason == REASON_WITHOUT_PRICE:
            errors.append(f"resolution {rd}: a vendor bar without a price has no delivered value to confirm")
            continue
        if not res.valid():
            errors.append(f"resolution {rd}: the confirmation is incomplete or the reviewer is the author")
            continue
        if issue.day is None or issue.day > cutoff:
            errors.append(f"resolution {rd}: a session after the cutoff")
            continue
        problem = _check_stated_observation(res, issue, field)
        if problem:
            errors.append(f"resolution {rd}: {problem}")
            continue
        bar = history.bar_on(issue.symbol, issue.day)
        if bar is None or bar_content_digest([bar_to_row(bar)]) != res.replacement_digest:
            errors.append(f"resolution {rd}: replacement digest differs from the delivered bar")
            continue
        delivered = getattr(bar, field, None)
        if delivered is None:
            errors.append(f"resolution {rd}: the field has no delivered value")
            continue
        try:
            multiplier = Decimal(res.share_multiplier)
        except (InvalidOperation, ValueError):
            errors.append(f"resolution {rd}: share_multiplier is not a decimal")
            continue
        if not multiplier.is_finite() or multiplier <= ZERO:
            errors.append(f"resolution {rd}: share_multiplier must be positive")
            continue
        try:
            info = verify_issuer_evidence(res.source_url, res.independent_source, acceptance_dir,
                                          vendor_hosts=excluded, fee_sha256=fee_sha256,
                                          source_url_validator=source_url_validator)
            doc = load_quotation_file(acceptance_dir, res.quotation_sha256, finding_digest=rd)
            if doc.get("field") != field:
                raise CorrectionError("the private quotation file names another field")
            quotations = doc.get("quotations")
            if not isinstance(quotations, list) or len(quotations) != 1 or "replacement" in doc:
                raise CorrectionError("a confirmation binds exactly 1 quotation and no replacement")
            _check_attestation(doc, res, field, multiplier)
            number = _quoted_price(quotations[0], field, acceptance_dir, info["sha256"])
            stated = to_cent(number * multiplier)
            if stated != to_cent(delivered):
                raise CorrectionError("the quoted number times the share multiplier is not the delivered value to the cent")
        except CorrectionError as exc:
            errors.append(f"resolution {rd}: {exc}")
            continue
        except (OSError, InvalidOperation) as exc:
            errors.append(f"resolution {rd}: the quotation cannot be read: {exc}")
            continue
        verified.append((res, issue))
    return tuple(verified), errors


def clear_second_source_findings(unresolved, cleared, history):
    """The second run (draft 1.4, order of work, steps 4 to 6). A check-12 finding of the
    final rows is cleared only when its symbol, session and field have a verified entry
    and the final value is the supported one: the delivered value for a confirmation, the
    replacement for a correction. Only a confirmation clears a ``missing_kibot_bar``
    finding. ``cleared`` maps (symbol, session, field) to a list of (kind, value). A
    ``vendor_bar_without_price`` finding is an error and is never cleared. This also
    clears a field that is still outside the limit after a valid entry (step 5)."""
    out = []
    for issue in unresolved:
        if issue.check == CHECK_SECOND_SOURCE and issue.is_flag:
            inputs = issue.inputs or {}
            field = inputs.get("field")
            bar = history.bar_on(issue.symbol, issue.day)
            value = getattr(bar, field, None) if bar is not None else None
            ok = False
            for kind, supported in cleared.get((issue.symbol, issue.day, field), ()):
                if inputs.get("reason") == REASON_MISSING and kind != "confirm_reported_value":
                    continue
                if value is not None and value == supported:
                    ok = True
                    break
            if ok:
                continue
        out.append(issue)
    return tuple(out)


@dataclass(frozen=True, slots=True)
class SavedCopy:
    """A saved copy as recorded: its bytes and their UTF-8 text. No line ending is
    translated, so a CR LF copy keeps CR LF in the text."""
    raw: bytes
    text: str


def read_saved_copy(acceptance_dir: str | Path, copy_sha: str) -> SavedCopy:
    """Read a saved notice copy ``<copy_sha>.txt`` and verify its SHA-256 on the bytes
    that were read. The evidence check reads and verifies the copy 1 time before this
    second verified read. Each notice check uses the object of this second read."""
    from trada.canonical import sha256_hex
    raw = (Path(acceptance_dir) / f"{copy_sha}.txt").read_bytes()
    if sha256_hex(raw) != copy_sha:
        raise CorrectionError("the issuer saved copy is missing or its digest differs")
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise CorrectionError("the issuer saved copy is not UTF-8 text") from exc
    return SavedCopy(raw, text)


# A copy is an exchange memo when its first text, after a byte order mark and white space,
# is SERIES ADJUSTMENT in any letter case. The detection is wide; H2 then is exact.
_MEMO_COPY = re.compile(r"[\ufeff\s]*SERIES ADJUSTMENT", re.IGNORECASE)
_MEMO_HEADING = re.compile(r"SERIES ADJUSTMENT [0-9]+(?:-[0-9]+)*\r?\n")
_UPPER_TOKEN = re.compile(r"\b[A-Z]{2,}\b")
_MEMO_HEADING_ERROR = ("the saved copy is a SERIES ADJUSTMENT memo and the recorded heading "
                       "is not its numbered heading")
_MEMO_BYTES_ERROR = "the memo heading and the quotation are not the first bytes of the saved copy"
_MEMO_ASCII_ERROR = "the memo quotation holds a non-ASCII character"
_MEMO_DATE_ERROR = "the memo quotation does not start with 1 complete notice date"
_MEMO_SUBJECT_ERROR = "the memo subject does not name the split of the flagged fund and no other fund"
# A 4-digit year 19xx or 20xx, or 2 digit groups joined by "/", "-" or ".".
_MEMO_OTHER_DATE = re.compile(r"(?<![0-9])(?:19|20)[0-9]{2}(?![0-9])|[0-9][/.-][0-9]")
_MEMO_OTHER_DATE_ERROR = "the memo quotation states a year or a numeric date after its notice date"


def is_memo_copy(text: str) -> bool:
    return _MEMO_COPY.match(text) is not None


def _check_memo_notice(heading: str, quoted: str, copy: SavedCopy, symbol: str) -> None:
    """Rule H2: the numbered heading and the quotation are the first bytes of the memo.
    The quotation is the notice date, 1 or 2 line breaks, the fund name with the symbol of
    the flagged fund in brackets, 1 line break and the split line. The split line ends at a
    line break or at the end of the copy."""
    if not _MEMO_HEADING.fullmatch(heading):
        raise CorrectionError(_MEMO_HEADING_ERROR)
    try:
        prefix = (heading + quoted).encode("utf-8")
    except UnicodeEncodeError as exc:
        raise CorrectionError(_MEMO_BYTES_ERROR) from exc
    if not copy.raw.startswith(prefix):
        raise CorrectionError(_MEMO_BYTES_ERROR)
    if not quoted.isascii():
        raise CorrectionError(_MEMO_ASCII_ERROR)
    # The quotation opens with 1 valid date token, the notice date.
    token = _EFFECTIVE_DATE.match(quoted)
    if _date_matches(heading) or token is None or len(_date_matches(token.group())) != 1:
        raise CorrectionError(_MEMO_DATE_ERROR)
    # Fail closed: after the notice date, no year and no numeric date of any form.
    if _MEMO_OTHER_DATE.search(quoted[token.end():]):
        raise CorrectionError(_MEMO_OTHER_DATE_ERROR)
    # The whole quotation states exactly 1 date token, and its only valid calendar date
    # is that token: an impossible opening date cannot borrow a later date.
    dates = _date_matches(quoted)
    if len(dates) != 1 or dates[0][:2] != token.span() or len(_EFFECTIVE_DATE.findall(quoted)) != 1:
        raise CorrectionError(_MEMO_DATE_ERROR)
    subject = re.fullmatch(r"(?:\r?\n){1,2}([^()\r\n]+)\(([^()\r\n]+)\)\r?\n([^()\r\n]+)",
                           quoted[token.end():])
    rest = copy.raw[len(prefix):]
    if (subject is None or subject.group(2) != symbol or "split" not in _words(subject.group(3))
            or _UPPER_TOKEN.search(subject.group(1) + "\n" + subject.group(3))
            or not (rest == b"" or rest.startswith((b"\n", b"\r\n")))):
        raise CorrectionError(_MEMO_SUBJECT_ERROR)


def _notice_quotation(res: "Resolution", acceptance_dir, copy: SavedCopy, copy_sha: str,
                      symbol: str) -> str:
    """The split-notice passage of a schema-8 entry (draft 1.4, rule 10; item 28). The
    public entry holds no quotation: ``quotation_sha256`` binds a private file with the
    record digest of the entry and the notice quotation with the SHA-256 of its saved copy.
    The file records the heading that the copy puts directly before the quoted text.

    The saved copy decides the form. An exchange memo copy must pass rule H2 for the
    flagged ``symbol``. Each other copy uses rule H1: the heading names the notice.

    The heading and the quotation are checked together as 1 passage (PR #11 review round
    1, blocker 1; moved item a). A split of 1 sentence between the heading and the
    quotation cannot hide a second document or a second date: the caller requires that
    the whole passage states exactly 1 date, the notice date. The passage must name no
    other document (a prospectus) and no other event date (a record date) on either side
    of the boundary. Return the passage."""
    doc = load_quotation_file(acceptance_dir, res.quotation_sha256, finding_digest=res.record_digest)
    if doc.get("field") != "split_notice_date":
        raise CorrectionError("the private quotation file does not name the field split_notice_date")
    notice = doc.get("notice")
    if not isinstance(notice, dict) or set(notice) != {"copy_sha256", "quoted", "heading", "effective_quoted"}:
        raise CorrectionError("the private quotation file has no notice quotation with its heading "
                              "and its first split-adjusted trading date")
    if notice["copy_sha256"] != copy_sha:
        raise CorrectionError("the notice quotation names another saved copy than its source")
    quoted, heading = notice["quoted"], notice["heading"]
    if not isinstance(quoted, str) or not quoted:
        raise CorrectionError("the notice quotation is empty")
    if not isinstance(heading, str) or not heading.strip():
        raise CorrectionError("the notice quotation has no recorded heading")
    passage = heading + quoted
    if is_memo_copy(copy.text):
        _check_memo_notice(heading, quoted, copy, symbol)
    else:
        if passage not in copy.text:
            raise CorrectionError("the recorded heading is not directly before the quotation in the saved copy")
        if not any(w in _NOTICE_TERMS for w in _words(heading)):
            raise CorrectionError("the recorded heading does not name a split notice")
    words = _words(passage)
    if any(w in _OTHER_DOCUMENT_TERMS for w in words):
        raise CorrectionError("the heading and the quotation name another document than the split notice")
    if any(w in _OTHER_EVENT_TERMS for w in words):
        raise CorrectionError("the heading and the quotation name another event date than the split notice")
    return passage


_EFFECTIVE_TERMS = ("split", "adjusted", "trading")


_BLANK = r"[ \t\u00a0]"
_GAP = rf"(?:{_BLANK}*\r?\n{_BLANK}*|{_BLANK}+)"
_MONTH = "(?:" + "|".join(_MONTH_NAMES) + ")"
_DAY = r"[0-9]{1,2}(?:st|nd|rd|th)?"
_EFFECTIVE_DATE = re.compile(rf"(?:{_MONTH}{_GAP}{_DAY},?|{_DAY}{_GAP}{_MONTH}){_GAP}[0-9]{{4}}")
_FULL_DATE_ERROR = "the effective passage must state exactly 1 full date with a 4-digit year"
_WEEKDAY_NAMES = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_WEEKDAY = "(?:" + "|".join(_WEEKDAY_NAMES) + ")"
# Rule E2: the exchange memo sentence that states the ex-date of the split. The whole
# quotation must match it. Only the label is matched in any letter case.
_EX_DATE_SENTENCE = re.compile(
    rf"(?i:ex-date|ex-distribution{_GAP}date){_GAP}for{_GAP}the{_GAP}(?:stock{_GAP})?split{_GAP}"
    rf"(?:is|will{_GAP}be){_GAP}(?:(?P<weekday>{_WEEKDAY}),{_GAP})?{_EFFECTIVE_DATE.pattern}\.")


def _notice_effective_date(res: Resolution, acceptance_dir: str | Path, copy: SavedCopy,
                           notice_date: date) -> date:
    """Read one full effective date from the quotation: rule E1 (the start of
    split-adjusted trading) or rule E2 (the ex-date sentence). The caller checks that it
    equals the ex-date of the flagged split."""
    doc = load_quotation_file(acceptance_dir, res.quotation_sha256, finding_digest=res.record_digest)
    quoted = (doc.get("notice") or {}).get("effective_quoted")
    if not isinstance(quoted, str) or not quoted.strip():
        raise CorrectionError("the notice has no quoted first split-adjusted trading date")
    text = copy.text
    if quoted not in text:
        raise CorrectionError("the quoted first split-adjusted trading date is absent from the saved copy")
    words = _words(quoted)
    sentence = _EX_DATE_SENTENCE.fullmatch(quoted)
    if not all(t in words for t in _EFFECTIVE_TERMS) and sentence is None:
        raise CorrectionError("the effective passage does not name the start of split-adjusted trading")
    matches = list(_EFFECTIVE_DATE.finditer(quoted))
    if len(matches) != 1:
        raise CorrectionError(_FULL_DATE_ERROR)
    token = matches[0]
    if any(c.isnumeric() for c in quoted[:token.start()] + quoted[token.end():]):
        raise CorrectionError(_FULL_DATE_ERROR)
    # The closed grammar is a subset of the calendar forms read by _date_matches.
    dates = _date_matches(token.group())
    if len(dates) != 1:
        raise CorrectionError(_FULL_DATE_ERROR)
    if not _quotation_date_complete(quoted, text):
        raise CorrectionError("the first split-adjusted trading date is not complete at its position in the saved copy")
    effective = dates[0][2]
    weekday = sentence.group("weekday") if sentence is not None else None
    actual = _WEEKDAY_NAMES[effective.weekday()]
    if weekday is not None and weekday != actual:
        raise CorrectionError(f"the effective passage names {weekday}, but {effective.isoformat()} "
                              f"is a {actual}")
    if effective <= notice_date:
        raise CorrectionError("the first split-adjusted trading date is not after the notice date")
    return effective


def verify_supplied_notices(resolutions, report, history, acceptance_dir, *, cutoff,
                            vendor_hosts: tuple[str, ...] = (), fee_sha256: str | None = None,
                            source_url_validator, schema8: bool = False):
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
        try:
            copy = read_saved_copy(acceptance_dir, info["sha256"])
        except CorrectionError as exc:
            errors.append(f"resolution {res.record_digest}: {exc}")
            continue
        text = copy.text
        quoted = res.quoted
        if schema8:
            try:
                quoted = _notice_quotation(res, acceptance_dir, copy, info["sha256"], issue.symbol)
            except CorrectionError as exc:
                errors.append(f"resolution {res.record_digest}: {exc}")
                continue
        if not quoted or quoted not in text:
            errors.append(f"resolution {res.record_digest}: the quotation is absent from the saved copy")
            continue
        if schema8:
            # Bind the notice to the split it describes: the effective date that
            # effective_quoted states must equal the ex-date of the flagged split. The
            # earlier notice date (announced_on) is judged by check 11 on the completed row.
            try:
                effective = _notice_effective_date(res, acceptance_dir, copy, announced_on)
            except CorrectionError as exc:
                errors.append(f"resolution {res.record_digest}: {exc}")
                continue
            if effective != split.ex_date:
                errors.append(f"resolution {res.record_digest}: the notice gives the first split-adjusted "
                              f"trading date {effective.isoformat()}, not the flagged ex-date "
                              f"{split.ex_date.isoformat()}")
                continue
        # One fact per quotation (item 17): the quotation must state exactly one date,
        # the supplied notice date. A date_time notice needs exactly one US Eastern time
        # in the quotation itself; no time is read from the rest of the copy. A date-only
        # document gives date_only and no time; check 11 then judges the row by A.8.
        dates = _stated_dates(quoted)
        if len(dates) != 1:
            errors.append(f"resolution {res.record_digest}: the quotation must state exactly one date (it states {len(dates)})")
            continue
        if announced_on not in dates:
            errors.append(f"resolution {res.record_digest}: the quotation does not state the notice date {announced_on.isoformat()}")
            continue
        if not _quotation_date_complete(quoted, text):
            errors.append(f"resolution {res.record_digest}: the notice date is not complete at its position in the saved copy")
            continue
        # Count every clock time, in any zone, before a publication time is selected
        # (PR #9 round 3, follow-up 4). A clock cut at the quotation boundary is refused.
        clocks = _quotation_clock_times(quoted)
        if kind == "date_time":
            times = _quotation_notice_times(quoted)
            if len(clocks) != 1 or len(times) != 1 or announced_at not in times:
                errors.append(f"resolution {res.record_digest}: the quotation must state exactly one US Eastern notice time {res.announcement_time}")
                continue
            if not _quotation_clocks_complete(quoted, text):
                errors.append(f"resolution {res.record_digest}: the notice time is not complete at its position in the saved copy")
                continue
        elif len(clocks) > 1:
            errors.append(f"resolution {res.record_digest}: a date-only quotation states {len(clocks)} clock times")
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


def _publisher(host: str) -> str:
    """The last 2 labels of a host: ``query1.finance.yahoo.com`` and ``finance.yahoo.com``
    count as 1 publisher (draft 1.4, rule 9). This is the strict side for ``example.co.uk``."""
    return ".".join(host.split(".")[-2:])


def verify_correct_facts(resolutions, report, history, acceptance_dir, *, cutoff,
                         vendor_hosts: tuple[str, ...] = (), fee_sha256: str | None = None,
                         source_url_validator, second_source_hosts: tuple[str, ...] = (),
                         schema8: bool = False):
    """Verify ``correct_fact`` corrections (items 20 and 25). Return (verified, errors).

    Item 20: a correction applies to the ``close`` of one regular bar that carries a
    check-3 large-move flag, identified by the symbol-aware affected-record digest. Item 25
    (schema 8): it also applies to the open or the close of a regular bar with a measured
    check-12 ``price_gap`` finding of that field. A correction never clears a
    ``missing_kibot_bar`` finding, and an open correction never clears a check-3 flag. One
    close correction joins both raw findings of that close: the check-3 flag and the
    check-12 close finding (draft 1.4, "What authorizes a correction", item 3).

    It needs two independent sources on 2 hosts that do not share their last 2 labels,
    each with a structured ``source_url`` through the shared validator, a saved copy under
    acceptance/ with its SHA-256, and a real retrieval date. When the entry clears a
    check-12 finding, directly or by the join, the second-source hosts are refused too
    (criterion 12). Under schema 8 the 2 quotations and the replacement come from the
    private quotation file (item 27); each quotation states exactly 1 complete number,
    its cell record names the field, and both state the replacement to the cent. The
    replacement is the cent that the 2 sources establish (criterion 15). The value must lie
    within the bar's low and high. Only the named field changes; the replacement digest is
    the content digest of the delivered bar with only that field replaced. 2 corrections of
    the same field of 1 bar are both refused. Reviewer is not the author."""
    from dataclasses import replace
    from decimal import Decimal, InvalidOperation
    from pathlib import Path
    from trada.data.cache import bar_to_row, bar_content_digest
    check3 = {i.record_digest: i for i in report.issues
              if i.is_flag and i.check == 3 and i.detail.startswith("close-to-close change")}
    check12 = {i.record_digest: i for i in report.issues if i.check == CHECK_SECOND_SOURCE}
    verified: list = []
    errors: list[str] = []
    for res in resolutions:
        if res.kind != "correct_fact":
            continue
        rd = res.record_digest
        if rd in check3:
            issue, field = check3[rd], "close"
        elif schema8 and rd in check12:
            issue = check12[rd]
            inputs = issue.inputs or {}
            if inputs.get("reason") != REASON_PRICE_GAP:
                errors.append(f"resolution {rd}: a correction clears only a measured price gap, "
                              f"not {inputs.get('reason')}")
                continue
            field = inputs.get("field")
        else:
            errors.append(f"resolution {rd}: no matching check-3 large-move flag"
                          + (" or check-12 price gap" if schema8 else ""))
            continue
        if not res.valid():
            errors.append(f"resolution {rd}: the correction is incomplete")
            continue
        if issue.day is None or issue.day > cutoff:
            errors.append(f"resolution {rd}: a session after the cutoff")
            continue
        if schema8:
            problem = _check_stated_observation(res, issue, field)
            if problem:
                errors.append(f"resolution {rd}: {problem}")
                continue
        bar = history.bar_on(issue.symbol, issue.day)
        if bar is None or bar.bar_class != "regular" or getattr(bar, field) is None:
            errors.append(f"resolution {rd}: the flagged record is not a regular bar")
            continue
        # The raw findings this one correction clears (a close joins check 3 and check 12).
        joined = [rd]
        if field == "close":
            for other in list(check3.values()) + [i for i in check12.values()
                                                   if (i.inputs or {}).get("field") == "close"
                                                   and (i.inputs or {}).get("reason") == REASON_PRICE_GAP]:
                if (other.symbol, other.day) == (issue.symbol, issue.day) and other.record_digest != rd:
                    joined.append(other.record_digest)
        clears_check12 = any(d in check12 for d in joined)
        excluded = tuple(vendor_hosts) + (tuple(second_source_hosts) if clears_check12 else ())
        quotations = None
        try:
            if schema8:
                doc = load_quotation_file(acceptance_dir, res.quotation_sha256, finding_digest=rd)
                if doc.get("field") != field:
                    raise CorrectionError("the private quotation file names another field")
                quotations = doc.get("quotations")
                if not isinstance(quotations, list) or len(quotations) != 2:
                    raise CorrectionError("a correction binds exactly 2 quotations")
                if not isinstance(doc.get("replacement"), str) or not doc.get("replacement"):
                    raise CorrectionError("the private quotation file holds no replacement value")
                if res.share_multiplier not in ("", "1"):
                    raise CorrectionError("a correction takes no share multiplier")
                _check_attestation(doc, res, field, Decimal(1))
                new_value = Decimal(doc["replacement"])
                if not new_value.is_finite() or new_value != to_cent(new_value):
                    raise CorrectionError("the replacement must be the cent that the 2 sources establish")
                new_value = to_cent(new_value)
            else:
                new_value = Decimal(res.corrected_close)
        except CorrectionError as exc:
            errors.append(f"resolution {rd}: {exc}")
            continue
        except (InvalidOperation, ValueError):
            errors.append(f"resolution {rd}: the replacement is not a decimal")
            continue
        if not new_value.is_finite() or new_value <= ZERO:
            errors.append(f"resolution {rd}: the corrected value must be positive")
            continue
        if bar.low is None or bar.high is None or not (bar.low <= new_value <= bar.high):
            errors.append(f"resolution {rd}: the corrected value is outside the bar's low and high")
            continue
        delivered = getattr(bar, field)
        if not delivered.is_finite():
            errors.append(f"resolution {rd}: the delivered price must be finite")
            continue
        if delivered == new_value:
            errors.append(f"resolution {rd}: the correction changes no value. Use confirm_reported_value")
            continue
        try:
            check_report_price(delivered)
        except ValueError:
            errors.append(f"resolution {rd}: the delivered price does not fit the report price form")
            continue
        sources: list[dict] = []
        ok = True
        pairs = ((res.source_url, res.independent_source, res.quoted),
                 (res.source_url_2, res.independent_source_2, res.quoted_2))
        for k, (url, ref, quoted) in enumerate(pairs):
            try:
                info = verify_issuer_evidence(url, ref, acceptance_dir, vendor_hosts=excluded,
                                              fee_sha256=fee_sha256,
                                              source_url_validator=source_url_validator)
                host = source_url_validator(url, vendor_hosts=excluded, fee_host=FEE_DOCUMENT_HOST)
                if schema8:
                    number = _quoted_price(quotations[k], field, acceptance_dir, info["sha256"])
                    if to_cent(number) != new_value:
                        raise CorrectionError("the quotation does not state the replacement to the cent")
                else:
                    copy = Path(acceptance_dir) / f"{info['sha256']}.txt"
                    text = copy.read_text("utf-8")
                    if not quoted or quoted not in text:
                        raise CorrectionError("the quotation is absent from the saved copy")
                    if not _quotation_states_close(quoted, new_value, text):
                        raise CorrectionError("the quotation does not state the corrected close to the cent")
            except CorrectionError as exc:
                errors.append(f"resolution {rd}: {exc}")
                ok = False
                break
            except (OSError, InvalidOperation) as exc:
                errors.append(f"resolution {rd}: the quotation cannot be read: {exc}")
                ok = False
                break
            sources.append({"source_url": url, "host": host, "sha256": info["sha256"]})
        if not ok:
            continue
        if (len(sources) != 2 or sources[0]["host"] == sources[1]["host"]
                or _publisher(sources[0]["host"]) == _publisher(sources[1]["host"])):
            errors.append(f"resolution {rd}: two independent sources on different hosts are required")
            continue
        corrected = replace(bar, **{field: new_value})
        if bar_content_digest([bar_to_row(corrected)]) != res.replacement_digest:
            errors.append(f"resolution {rd}: replacement digest differs from the corrected bar")
            continue
        verified.append((res, issue.symbol, issue.day, corrected, getattr(bar, field), new_value,
                         tuple(sources), field, tuple(joined)))
    # 2 corrections of the same field of 1 bar are both refused, so 2 different
    # replacements for one field cannot both apply (draft 1.4, rule 4).
    from collections import Counter
    targets = Counter((v[1], v[2], v[7]) for v in verified)
    kept = []
    for v in verified:
        if targets[(v[1], v[2], v[7])] > 1:
            errors.append(f"resolution {v[0].record_digest}: 2 corrections name the {v[7]} of "
                          f"{v[1]} on {v[2].isoformat()}; both are refused")
        else:
            kept.append(v)
    return tuple(kept), errors


def apply_corrections(history, verified_corrections):
    """Return a new History with each verified correction applied (items 20 and 25).
    Only the named field changes; every other bar field and all events stay as delivered.
    The corrections replace different fields, so the result does not depend on their
    order (draft 1.4, order of work, step 2)."""
    from dataclasses import replace
    if not verified_corrections:
        return history
    bars = {s: tuple(history.bars_of(s)) for s in history.symbols}
    for item in verified_corrections:
        symbol, day, new = item[1], item[2], item[5]
        field = item[7] if len(item) > 7 else "close"
        rows = list(bars.get(symbol, ()))
        for idx, b in enumerate(rows):
            if b.day == day:
                rows[idx] = replace(b, **{field: new})
                break
        bars[symbol] = tuple(rows)
    return History(calendar=history.calendar, start=history.start, bars=bars,
                   dividends=history.dividends, splits=history.splits, terminations=history.terminations)


def large_move_flags(symbol: str, bars: tuple[Bar, ...], splits: tuple[Split, ...],
                     thresholds: QualityThresholds) -> tuple[QualityIssue, ...]:
    """The check-3 close-to-close flags of 1 symbol's bars, with the digests that the full
    checks give them. The guard uses them to verify the check-3 flag that a close
    correction joins (criterion 9)."""
    issues: list[QualityIssue] = []
    _check_flags(symbol, bars, (), splits, thresholds, issues)
    return tuple(i for i in issues if i.detail.startswith("close-to-close change"))


def confirmed_correction_issues(unresolved, corrected_bars):
    """A corrected close counts as confirmed for check 3 (item 20): drop the large-move
    flag of its bar from the unresolved issues. ``corrected_bars`` is an iterable of
    (symbol, day) pairs, read as close corrections, or (symbol, day, field) triples. An
    open correction never clears a check-3 flag (draft 1.4). Any other issue the corrected
    rows raise stays."""
    closes = set()
    for item in corrected_bars:
        field = item[2] if len(item) > 2 else "close"
        if field == "close":
            closes.add((item[0], item[1]))
    if not closes:
        return tuple(unresolved)
    return tuple(i for i in unresolved
                 if not (i.check == 3 and i.detail.startswith("close-to-close change")
                         and (i.symbol, i.day) in closes))


@dataclass(frozen=True)
class QualityIssue:
    check: int
    symbol: str
    day: date | None
    detail: str
    is_flag: bool
    record_digest: str
    # The flagged observation's inputs; a dividend confirmation binds to them (S5).
    inputs: Mapping[str, object] | None = None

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
    # Check 12 counts for each symbol and year (draft 1.5); None when check 12 did not run.
    second_source_counts: dict | None = None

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
    # Each check-4 and check-5 issue binds its own event row. So the refusal prints the
    # digest of that event, also when a split and a dividend share the ex-date (PR #9
    # round-3 follow-up: a dividend with no pay date printed the split digest).
    from trada.data.cache import events_to_rows
    for split in splits:
        row = {"event": events_to_rows((), (split,), ())[0]}
        factor = split.factor
        if not factor > ZERO or factor < th.split_factor_min or factor > th.split_factor_max:
            issues.append(_issue(4, symbol, split.ex_date,
                                 f"split factor {factor} outside the allowed range", is_flag=False,
                                 inputs=row))
        if split.new is None or split.old is None:
            issues.append(_issue(5, symbol, split.ex_date, "split needs both numbers", is_flag=False,
                                 inputs=row))
    for div in dividends:
        row = {"event": events_to_rows((div,), (), ())[0]}
        if div.amount is not None and div.amount < ZERO:
            issues.append(_issue(4, symbol, div.ex_date, "negative distribution is rejected", is_flag=False,
                                 inputs=row))
        if div.pay_date is None:
            issues.append(_issue(5, symbol, div.ex_date, "dividend needs a pay date", is_flag=False,
                                 inputs=row))
        if div.amount is None:
            issues.append(_issue(5, symbol, div.ex_date, "dividend needs an amount", is_flag=False,
                                 inputs=row))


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


# --- check 12: the gross-error check against the second source (draft 1.4, items 24-26) ---

CHECK_SECOND_SOURCE = 12
REASON_IN_BAND = "in_band"
REASON_PRICE_GAP = "price_gap"
REASON_MISSING = "missing_kibot_bar"
REASON_WITHOUT_PRICE = "vendor_bar_without_price"
SECOND_SOURCE_FIELDS = ("open", "close")


def gross_error(source: Decimal, second: Decimal, limit_bps: Decimal) -> bool:
    """The measure of item 25: flag when 10,000 x abs(source - second) > limit x second.
    The denominator is the second-source value. Equality is not a flag. Exact decimals
    with enough precision for the products, and no division."""
    from decimal import localcontext
    with localcontext() as ctx:
        ctx.prec = 80
        return Decimal(10000) * abs(source - second) > limit_bps * second


def _empty_counts() -> dict[str, int]:
    return {"regular": 0, "no_trade": 0, "no_eligible_price": 0, REASON_IN_BAND: 0,
            REASON_PRICE_GAP: 0, REASON_MISSING: 0, REASON_WITHOUT_PRICE: 0}


def second_source_finding(symbol: str, bar: Bar, field: str, reason: str,
                          second_value: str) -> QualityIssue:
    """1 raw finding of check 12. Its digest binds check 12, the symbol, the session, the
    field, the content digest of the bar and the second-source value of that field or the
    reason ``missing_kibot_bar`` (draft 1.4, rule 1). The bar digest holds no symbol, so the
    finding digest carries it. A ``vendor_bar_without_price`` finding is an error: no entry
    clears it. The other findings block until a resolution clears them."""
    from trada.data.cache import bar_content_digest, bar_to_row
    inputs = {"field": field, "reason": reason, "bar_class": bar.bar_class,
              "bar_digest": bar_content_digest([bar_to_row(bar)]), "second_source": second_value}
    return _issue(CHECK_SECOND_SOURCE, symbol, bar.day, f"{reason} {field}",
                  is_flag=reason != REASON_WITHOUT_PRICE, inputs=inputs)


def second_source_bar_findings(symbol: str, bar: Bar, second: tuple[Decimal, Decimal] | None,
                               limit_bps: Decimal) -> tuple[QualityIssue, ...]:
    """Compute check-12 findings for 1 bar against its second-source (open, close) pair or None."""
    for field in SECOND_SOURCE_FIELDS:
        value = getattr(bar, field)
        if value is not None:
            try:
                check_report_price(value)
            except ValueError as exc:
                raise ValueError(
                    f"vendor {symbol} {bar.day.isoformat()} {field}: "
                    "the delivered price does not fit the report price form"
                ) from exc
    if second is None:
        return tuple(
            second_source_finding(symbol, bar, field, REASON_MISSING, REASON_MISSING)
            for field in SECOND_SOURCE_FIELDS
        )
    if bar.bar_class != "regular":
        return (second_source_finding(
            symbol, bar, "open_and_close", REASON_WITHOUT_PRICE,
            f"{second[0]}/{second[1]}"
        ),)
    issues: list[QualityIssue] = []
    for field, second_value in zip(SECOND_SOURCE_FIELDS, second):
        value = getattr(bar, field)
        if value is not None and not gross_error(value, second_value, limit_bps):
            continue
        issues.append(second_source_finding(symbol, bar, field, REASON_PRICE_GAP,
                                            str(second_value)))
    return tuple(issues)


def check_second_source(history: History, second_source, limit_bps: Decimal, *,
                        cutoff: date | None = None) -> tuple[list[QualityIssue], dict]:
    """Check 12 (draft 1.4, scope of item 26(d)). It starts from each vendor bar of each
    class, not from the second-source rows. It looks for the second-source row first, then
    reads the bar class. Each field (open, close) gets exactly 1 outcome:
    ``missing_kibot_bar`` (no second-source row, any bar class), ``in_band``,
    ``price_gap`` (a regular bar), or 1 ``vendor_bar_without_price`` finding for a bar that
    is not regular while the second source has a row. No field is skipped. Return the
    findings and the counts for each symbol and year."""
    if second_source is None:
        raise ValueError("check 12 needs the verified second-source input; it is never skipped")
    issues: list[QualityIssue] = []
    counts: dict[str, dict[str, dict[str, int]]] = {}
    for symbol in history.symbols:
        rows = second_source.get(symbol, {})
        per_year = counts.setdefault(symbol, {})
        for bar in history.bars_of(symbol):
            if cutoff is not None and bar.day > cutoff:
                continue
            c = per_year.setdefault(str(bar.day.year), _empty_counts())
            c[bar.bar_class] += 1
            second = rows.get(bar.day)
            bar_issues = second_source_bar_findings(symbol, bar, second, limit_bps)
            issues.extend(bar_issues)
            if second is None:
                c[REASON_MISSING] += len(bar_issues)
            elif bar.bar_class != "regular":
                c[REASON_WITHOUT_PRICE] += len(bar_issues)
            else:
                c[REASON_PRICE_GAP] += len(bar_issues)
                c[REASON_IN_BAND] += len(SECOND_SOURCE_FIELDS) - len(bar_issues)
    return issues, counts


def check_fixed_close(history: History, symbol: str, session: date, value: Decimal) -> str | None:
    """The EEM control (draft 1.4): the completed regular bar of ``symbol`` on ``session``
    must have a close equal to ``value``, compared as exact decimals (23.340 is equal,
    23.341 is not). Return None on a pass, else the reason. A missing bar, a bar that is
    not regular or a bar with no close fails. A confirmation does not change the close, so
    a wrong close with a confirmation fails. A close within the gross-error limit of the
    second source but not equal to the value fails."""
    bar = history.bar_on(symbol, session)
    if bar is None:
        return f"the fixed-close control has no {symbol} bar on {session.isoformat()}"
    if bar.bar_class != "regular" or bar.close is None:
        return f"the fixed-close control {symbol} bar on {session.isoformat()} has no regular close"
    if bar.close != value:
        return f"the fixed-close control {symbol} close on {session.isoformat()} is not the registered value"
    return None


# --- check 13: the split ratio in prices ---------------------------------------------------

CHECK_SPLIT_RATIO = 13
SPLIT_SEVERAL = "several splits on the ex-date"
SPLIT_NO_PRICE = "no price for the split ratio check"
SPLIT_RATIO = "the price step differs from the split factor"
_SPLIT_RATIO_MESSAGES = {
    SPLIT_RATIO: ("the open of the ex-date and the close of the session before differ from the "
                  "split factor by more than the registered return_flag"),
    SPLIT_NO_PRICE: ("the split ratio check has no regular session before the ex-date, or no "
                     "positive open on the ex-date, or no positive close on the session before"),
    SPLIT_SEVERAL: "the symbol has several splits on this date; the owner must reconcile them",
}


def _positive_price(value: Decimal | None) -> bool:
    return value is not None and value.is_finite() and value > ZERO


def check_split_ratio(history: History, symbol: str, return_flag: Decimal, *,
                      cutoff: date) -> list[QualityIssue]:
    """Check 13: a gross price check of each split of ``symbol`` on or before the cutoff.
    ``F x open[e] / close[d]`` must be within ``return_flag`` of 1, where e is the ex-date,
    d the session before and F = new / old. The check compares exact products, with no
    division: ``abs(new x open - old x close) > return_flag x old x close`` refuses. It
    proves no factor and no notice. It reads only the raw open of e and the raw close of d."""
    from fractions import Fraction
    from trada.data.cache import events_to_rows
    calendar = history.calendar
    splits = history.splits.get(symbol, ())
    issues: list[QualityIssue] = []
    for split in splits:
        e = split.ex_date
        if e > cutoff:
            continue
        inputs = {"event": events_to_rows((), (split,), ())[0]}
        if sum(1 for other in splits if other.ex_date == e) > 1:
            issues.append(_issue(CHECK_SPLIT_RATIO, symbol, e, SPLIT_SEVERAL, is_flag=False, inputs=inputs))
            continue
        d = calendar.session_before(e) if calendar.is_session_day(e) else None
        bar_d = history.bar_on(symbol, d) if d is not None else None
        bar_e = history.bar_on(symbol, e) if d is not None else None
        if (bar_d is None or bar_e is None or bar_d.bar_class != "regular"
                or bar_e.bar_class != "regular" or not _positive_price(bar_d.close)
                or not _positive_price(bar_e.open)):
            issues.append(_issue(CHECK_SPLIT_RATIO, symbol, e, SPLIT_NO_PRICE, is_flag=False, inputs=inputs))
            continue
        # Exact rational values of the parsed decimal strings: no float and no rounding.
        new, old = Fraction(split.new), Fraction(split.old)
        open_e, close_d, limit = Fraction(bar_e.open), Fraction(bar_d.close), Fraction(return_flag)
        if abs(new * open_e - old * close_d) > limit * old * close_d:
            issues.append(_issue(CHECK_SPLIT_RATIO, symbol, e, SPLIT_RATIO, is_flag=False, inputs=inputs))
    return issues


def _original_split_row(row: Mapping[str, object]) -> dict[str, object]:
    return {**row, "announced_on": "", "announcement_evidence_kind": "", "announcement_time": ""}


def split_ratio_lines(issue: QualityIssue, supplies: tuple[Resolution, ...],
                      resolutions_file: str) -> list[str]:
    """The refusal lines of a check-13 issue: 1 line for the split, and 1 line for each
    applied ``supply_missing_fact`` entry in ``supplies`` that completed the notice of this
    split. The caller passes only applied supplies, never a stale entry. The entry is found
    by the check-11 digest of the original row with the symbol, and its replacement digest
    is the digest of the completed row. No price is printed."""
    from trada.data.cache import event_content_digest
    lines = [f"split {issue.symbol} {issue.day.isoformat() if issue.day else '-'}: "
             f"{_SPLIT_RATIO_MESSAGES[issue.detail]}"]
    row = (issue.inputs or {}).get("event")
    if not isinstance(row, Mapping):
        raise ValueError(f"check-13 issue {issue.record_digest} has no event row")
    record = _issue(11, issue.symbol, issue.day, "split not known before the open of its ex-date",
                    is_flag=False, inputs={"event": _original_split_row(row)}).record_digest
    completed = event_content_digest([row])
    for res in supplies:
        if (res.kind == "supply_missing_fact" and res.record_digest == record
                and res.replacement_digest == completed):
            shas = re.findall(r"sha256:([0-9a-f]{64})", res.independent_source)
            lines.append(f"resolution {record} in {resolutions_file}, entry_digest {entry_digest(res)}, "
                         f"copy_sha256 {shas[0] if shas else '-'}")
    return lines


def run_quality_checks(history: History, thresholds: QualityThresholds, *,
                       required_start: date, required_end: date,
                       field_definitions_ok: bool = True,
                       known_through: date | None = None,
                       required_symbols: tuple[str, ...] | None = None,
                       symbol_starts: Mapping[str, date] | None = None,
                       notice_check: bool = False,
                       second_source=None,
                       gross_error_limit_bps: Decimal | None = None) -> QualityReport:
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
            issues.extend(check_split_ratio(history, symbol, thresholds.return_flag, cutoff=required_end))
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
    counts = None
    if gross_error_limit_bps is not None:
        # Check 12 runs for a schema-8 registration only. With no verified second-source
        # input it is an error; it is never skipped (draft 1.4, item 8).
        found, counts = check_second_source(history, second_source, gross_error_limit_bps,
                                            cutoff=required_end)
        issues.extend(found)
    return QualityReport(tuple(issues), field_definitions_ok, unknown, counts)