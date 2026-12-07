"""Certificate check hook and the basic file check.

trada-0005 replaces ``basic_certificate_check`` with its verify function behind
the same hook. The basic check needs these fields only: ``result``, ``demo``,
``created_at``, ``identity`` and ``content_hash``.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Mapping, Protocol

from trada.canonical import CanonicalError, hash_canonical, sha256_tag
from trada.clock import parse_ts

REQUIRED_FIELDS = ("result", "demo", "created_at", "identity", "content_hash")
STATUSES = ("ok", "demo", "missing", "unreadable", "hash_mismatch", "failed", "future_dated",
            "expired", "identity_unknown", "identity_mismatch")


@dataclass(frozen=True)
class CertificateContext:
    path: Path
    now: datetime
    running_identity: Mapping[str, Any] | None
    max_age_days: int


@dataclass(frozen=True)
class CertificateResult:
    status: str
    certificate_hash: str | None
    reasons: tuple[str, ...] = field(default=())

    @property
    def exploratory(self) -> bool:
        """Any status other than ``ok`` makes a paper session exploratory."""
        return self.status != "ok"

    @property
    def blocks_paper(self) -> bool:
        return self.status == "demo"

    def to_data(self) -> dict[str, Any]:
        return {"status": self.status, "certificate_hash": self.certificate_hash,
                "exploratory": self.exploratory, "reasons": list(self.reasons)}


class CertificateCheck(Protocol):
    def __call__(self, ctx: CertificateContext) -> CertificateResult: ...


def _no_float(value: str) -> Any:
    raise ValueError("float is not allowed")


def basic_certificate_check(ctx: CertificateContext) -> CertificateResult:
    path = Path(ctx.path)
    if not path.exists():
        return CertificateResult("missing", None, ("no certificate file",))
    try:
        raw = path.read_bytes()
    except OSError as exc:
        return CertificateResult("unreadable", None, (f"cannot read: {exc.strerror or exc}",))
    file_hash = sha256_tag(raw)
    # 1. demo = true blocks, whatever else is wrong in the document. Decode
    #    without the float rule first, so an unrelated value cannot hide it.
    try:
        loose = json.loads(raw.decode("utf-8"))
    except ValueError as exc:
        return CertificateResult("unreadable", file_hash, (f"not JSON: {exc}",))
    if isinstance(loose, dict) and loose.get("demo") is True:
        return CertificateResult("demo", file_hash, ("demo certificate",))
    # 2. The certificate itself must have no float value.
    try:
        doc = json.loads(raw.decode("utf-8"), parse_float=_no_float)
    except ValueError as exc:
        return CertificateResult("unreadable", file_hash, (f"not valid: {exc}",))
    if not isinstance(doc, dict):
        return CertificateResult("unreadable", file_hash, ("not a JSON object",))
    missing = [name for name in REQUIRED_FIELDS if name not in doc]
    if missing:
        return CertificateResult("unreadable", file_hash, (f"missing fields: {', '.join(missing)}",))
    if (doc["result"] not in ("pass", "fail") or not isinstance(doc["demo"], bool)
            or not isinstance(doc["identity"], dict) or not isinstance(doc["content_hash"], str)):
        return CertificateResult("unreadable", file_hash, ("a field has a wrong type",))
    try:
        created_at = parse_ts(doc["created_at"])
    except (TypeError, ValueError) as exc:
        return CertificateResult("unreadable", file_hash, (f"created_at: {exc}",))

    body = {k: v for k, v in doc.items() if k != "content_hash"}
    try:
        computed = hash_canonical(body)
    except CanonicalError as exc:
        return CertificateResult("unreadable", file_hash, (f"not canonical: {exc}",))
    if computed != doc["content_hash"]:
        return CertificateResult("hash_mismatch", file_hash, ("content_hash does not match",))
    if doc["result"] != "pass":
        return CertificateResult("failed", file_hash, ("result is not pass",))
    if created_at > ctx.now:
        return CertificateResult("future_dated", file_hash, ("created_at is in the future",))
    if ctx.now - created_at > timedelta(days=ctx.max_age_days):
        return CertificateResult("expired", file_hash, (f"older than {ctx.max_age_days} days",))
    if ctx.running_identity is None:
        return CertificateResult("identity_unknown", file_hash,
                                 ("the signal source gives no identity",))
    if dict(doc["identity"]) != dict(ctx.running_identity):
        return CertificateResult("identity_mismatch", file_hash,
                                 ("the certificate identity is not the running identity",))
    return CertificateResult("ok", file_hash, ())
