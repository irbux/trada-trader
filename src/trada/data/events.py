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
from datetime import date, time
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
    announced_at: time | None = None

    def __post_init__(self) -> None:
        if self.amount < ZERO:
            raise EventError(f"{self.symbol}: a negative distribution is rejected")
        if self.evidence_kind is not None and self.evidence_kind not in EVIDENCE_KINDS:
            raise EventError(f"{self.symbol}: unknown announcement evidence kind")
        if self.announced_at is not None and self.evidence_kind != "date_time":
            raise EventError(f"{self.symbol}: a notice time needs evidence kind date_time")


@dataclass(frozen=True)
class Split:
    symbol: str
    ex_date: date
    new: Decimal
    old: Decimal
    announced_on: date | None = None
    evidence_kind: str | None = None
    announced_at: time | None = None
    cash_in_lieu: bool = False
    cash_in_lieu_pay_date: date | None = None
    cash_in_lieu_amount: Decimal | None = None
    cash_in_lieu_announced_on: date | None = None
    cash_in_lieu_evidence_kind: str | None = None
    cash_in_lieu_announced_at: time | None = None

    def __post_init__(self) -> None:
        if self.old <= ZERO or self.new <= ZERO:
            raise EventError(f"{self.symbol}: a split factor must be positive")
        if self.evidence_kind is not None and self.evidence_kind not in EVIDENCE_KINDS:
            raise EventError(f"{self.symbol}: unknown announcement evidence kind")
        if self.announced_at is not None and self.evidence_kind != "date_time":
            raise EventError(f"{self.symbol}: a notice time needs evidence kind date_time")
        if self.cash_in_lieu_amount is not None and self.cash_in_lieu_amount < ZERO:
            raise EventError(f"{self.symbol}: a negative cash-in-lieu amount is rejected")
        if self.cash_in_lieu_evidence_kind is not None and self.cash_in_lieu_evidence_kind not in EVIDENCE_KINDS:
            raise EventError(f"{self.symbol}: unknown settlement evidence kind")
        if self.cash_in_lieu_announced_at is not None and self.cash_in_lieu_evidence_kind != "date_time":
            raise EventError(f"{self.symbol}: a settlement notice time needs evidence kind date_time")

    @property
    def factor(self) -> Decimal:
        return self.new / self.old

    @property
    def has_documented_settlement(self) -> bool:
        # A documented settlement needs the flag, a pay date AND an explicit amount.
        # Without an amount the below-step part stays an exact-decimal asset (R7/S5, Q4).
        return (self.cash_in_lieu and self.cash_in_lieu_pay_date is not None
                and self.cash_in_lieu_amount is not None)


@dataclass(frozen=True)
class Termination:
    symbol: str
    day: date
    proceeds: Decimal | None = None

    def __post_init__(self) -> None:
        # proceeds is a rate: USD for each share on the share basis of the termination
        # day (Q-C). A negative rate is rejected; None is unresolved consideration.
        if self.proceeds is not None and self.proceeds < ZERO:
            raise EventError(f"{self.symbol}: a negative liquidation rate is rejected")


def is_known_before_open(announced_on: date | None, evidence_kind: str | None,
                         decision_session: date, announced_at: time | None = None,
                         close_time: time | None = None) -> bool:
    """The known-terms rule of A.8 for an action of the session after ``decision_session``.

    A notice dated before ``d`` is known. A notice on ``d`` is known only with a
    time (``date_time``) strictly before the exchange close of ``d``; a date-only
    notice on ``d`` is not known. ``close_time`` is the close of ``d`` (16:00, or
    the scheduled early close). Without a close time, a timed notice on ``d`` is
    treated as before the close only when a time is given.
    """
    if announced_on is None:
        return False
    if announced_on < decision_session:
        return True
    if announced_on == decision_session:
        if evidence_kind != "date_time" or announced_at is None:
            return False
        return announced_at < (close_time if close_time is not None else time(16, 0))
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