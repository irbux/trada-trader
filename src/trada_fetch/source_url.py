"""The structured independent-source URL validator (B2 root cause, X1).

A confirmation's ``source_url`` holds exactly one URL and nothing else. ``urllib.parse``
parses it: the scheme must be https, a hostname must be present and made only of letters,
digits, dots and hyphens, with no whitespace and no user info, and an explicit port must
be a number in 0-65535. A numeric address form (a last hostname label of all digits or
starting with 0x) is refused. The vendor data hosts and the fee-document host are refused
on the parsed lowercase hostname. Both gates (snapshot and guard) share this one
function. The core package holds no urllib import, so the validator lives here and is
injected into the guard by the real-backtest handler.
"""

from __future__ import annotations

import ipaddress
import re
from urllib.parse import urlsplit

_HOST_RE = re.compile(r"[a-z0-9.-]+")


class SourceUrlError(ValueError):
    """The source_url is not one valid independent https URL."""


def validate_source_url(source_url, *, vendor_hosts: tuple[str, ...] = (), fee_host: str = "") -> str:
    """Return the parsed lowercase hostname of one valid independent https source URL.

    A free-text citation, a Markdown link, a parenthesized or comma-suffixed address, a
    vendor host or subdomain, and the fee-document host are all refused. Any explanation
    belongs in a separate free-text field that no host check reads.
    """
    if not isinstance(source_url, str) or not source_url:
        raise SourceUrlError("the confirmation has no source_url")
    if any(c.isspace() for c in source_url):
        raise SourceUrlError("source_url must hold exactly one URL with no whitespace")
    try:
        parts = urlsplit(source_url)
    except ValueError as exc:
        raise SourceUrlError("source_url is not a valid URL") from exc
    if parts.scheme != "https":
        raise SourceUrlError("source_url must use the https scheme")
    if parts.username is not None or parts.password is not None:
        raise SourceUrlError("source_url must carry no user info")
    try:
        parts.port
    except ValueError as exc:
        raise SourceUrlError("source_url port must be a number in 0-65535") from exc
    host = (parts.hostname or "").lower()
    if not host or not _HOST_RE.fullmatch(host):
        raise SourceUrlError("source_url has no hostname made only of letters, digits, dots and hyphens")
    # Validate the hostname labels before the vendor comparison: a trailing dot
    # (eodhd.com.) otherwise equals no vendor host and bypasses the check. Refuse an
    # empty label (a leading or trailing dot, or '..'), a label that starts or ends with
    # a hyphen, and an IP-address hostname.
    labels = host.split(".")
    if any(not label for label in labels):
        raise SourceUrlError("source_url hostname has an empty label (a leading or trailing dot, or '..')")
    if any(label.startswith("-") or label.endswith("-") for label in labels):
        raise SourceUrlError("source_url hostname label starts or ends with a hyphen")
    # A legacy numeric IPv4 spelling (2130706433, 0x7f.1, 127.1) passes ip_address as a
    # named host, but the local IPv4 parser reads it as an address. A domain's last label
    # is never all digits and never starts with 0x.
    last = labels[-1]
    if last.isdigit() or last.startswith("0x"):
        raise SourceUrlError("source_url hostname must not be a numeric address form")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass  # a named host, not an IP literal
    else:
        raise SourceUrlError("source_url hostname must not be an IP address")
    for vendor in vendor_hosts:
        v = vendor.lower()
        if host == v or host.endswith("." + v):
            raise SourceUrlError("source_url is the data vendor itself, not an independent source")
    if fee_host:
        f = fee_host.lower()
        if host == f or host.endswith("." + f):
            raise SourceUrlError("source_url is the fee document, not price evidence")
    return host