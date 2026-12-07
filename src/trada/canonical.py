"""Canonical JSON and SHA-256 helpers.

Canonical JSON: UTF-8, sorted keys, separators ``,`` and ``:``, no extra white
space, ``ensure_ascii=False``. A ``float`` is refused. A ``Decimal`` is written
as a plain decimal string.
"""

from __future__ import annotations

import enum
import hashlib
import json
from collections.abc import Mapping
from datetime import date, datetime
from decimal import Decimal
from typing import Any

from trada.clock import format_ts

HASH_PREFIX = "sha256:"


class CanonicalError(ValueError):
    """A value cannot be written as canonical JSON."""


def decimal_str(value: Decimal) -> str:
    if not value.is_finite():
        raise CanonicalError(f"decimal is not finite: {value!r}")
    if value.is_zero():
        value = abs(value)
    return format(value, "f")


def to_jsonable(value: Any) -> Any:
    """Convert a value to plain JSON types. Refuse ``float``."""
    if value is None or isinstance(value, (str, bool)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        raise CanonicalError("float is not allowed; use decimal.Decimal")
    if isinstance(value, Decimal):
        return decimal_str(value)
    if isinstance(value, enum.Enum):
        return to_jsonable(value.value)
    if isinstance(value, datetime):
        return format_ts(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise CanonicalError(f"object key must be a string: {key!r}")
            out[key] = to_jsonable(item)
        return out
    if isinstance(value, (list, tuple)):
        return [to_jsonable(item) for item in value]
    raise CanonicalError(f"type is not allowed in canonical JSON: {type(value).__name__}")


def canonical_dumps(value: Any) -> str:
    return json.dumps(
        to_jsonable(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def canonical_bytes(value: Any) -> bytes:
    return canonical_dumps(value).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_tag(data: bytes) -> str:
    return HASH_PREFIX + sha256_hex(data)


def hash_canonical(value: Any) -> str:
    """``sha256:`` plus the SHA-256 of the canonical JSON of ``value``."""
    return sha256_tag(canonical_bytes(value))
