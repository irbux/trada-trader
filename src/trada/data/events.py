"""Dividend, split and termination events, and the known-terms rule (design A.8).

A dividend ``amount`` is the cash paid for each share as paid on the ex-date.
When a split falls on the same date, the distribution for each old share is
``amount * F`` (A.8). The entitlement uses the share count before both actions.

The announcement carries a date and a kind of evidence: ``date_only`` or
``date_time``. An action of session ``e`` is known before its open when the
notice date is before ``d`` (the session before ``e``), or is on ``d`` with a
time (``date_time``). A date-only notice on ``d`` is not known.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

ZERO = Decimal(0)
ONE = Decimal(1)
EVIDENCE_KINDS = frozenset({"date_only", "date_time"})


class EventError(ValueError):
    """An event is missing a required term or has an invalid value."""


@dataclass(frozen=True)
class Dividend:
    symbol: str
    ex_date: date
    amount: Decimal
    pay_date: date | None = None
    record_date: date | None = None
    announced_on: date | None = None
    evidence_kind: str | None = None

    def __post_init__(self) -> None:
        if self.amount < ZERO:
            raise EventError(f"{self.symbol}: a negative distribution is rejected")
        if self.evidence_kind is not None and self.evidence_kind not in EVIDENCE_KINDS:
            raise EventError(f"{self.symbol}: unknown announcement evidence kind")


@dataclass(frozen=True)
class Split:
    symbol: str
    ex_date: date
    new: Decimal
    old: Decimal
    announced_on: date | None = None
    evidence_kind: str | None = None
    cash_in_lieu: bool = False

    def __post_init__(self) -> None:
        if self.old <= ZERO or self.new <= ZERO:
            raise EventError(f"{self.symbol}: a split factor must be positive")
        if self.evidence_kind is not None and self.evidence_kind not in EVIDENCE_KINDS:
            raise EventError(f"{self.symbol}: unknown announcement evidence kind")

    @property
    def factor(self) -> Decimal:
        return self.new / self.old


@dataclass(frozen=True)
class Termination:
    symbol: str
    day: date
    proceeds: Decimal | None = None


def is_known_before_open(announced_on: date | None, evidence_kind: str | None,
                         decision_session: date) -> bool:
    """The known-terms rule of A.8 for an action of the session after ``decision_session``."""
    if announced_on is None:
        return False
    if announced_on < decision_session:
        return True
    if announced_on == decision_session:
        return evidence_kind == "date_time"
    return False


def split_factor_on(splits: tuple[Split, ...], day: date) -> Decimal:
    """The product of the split factors with ex-date ``day`` (1 when none)."""
    factor = ONE
    for split in splits:
        if split.ex_date == day:
            factor *= split.factor
    return factor


def distribution_per_old_share(dividends: tuple[Dividend, ...], splits: tuple[Split, ...],
                               day: date) -> Decimal:
    """D for ex-date ``day``: each dividend amount times the split factor of that date."""
    factor = split_factor_on(splits, day)
    total = ZERO
    for div in dividends:
        if div.ex_date == day:
            total += div.amount * factor
    return total