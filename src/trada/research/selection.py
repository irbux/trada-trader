"""The selection rule of A.5 (design C.8, F tests T23, T26).

A variant whose kill state or funding failure latched in the training window
cannot win. The score is the annualized daily sample Sharpe with rate 0, rounded
half-even to 6 decimal places. The highest eligible value wins; a tie goes to the
variant earlier in the grid order. A zero variance is undefined and cannot win.
If no variant can win, the fold cannot certify. Flags are never an input (D.8).
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN
from typing import Sequence

from trada.backtest.metrics import UNDEFINED, sharpe

SIX_DP = Decimal("0.000001")


@dataclass(frozen=True)
class VariantOutcome:
    number: int
    returns: Sequence[float]
    kill_latched: bool
    funding_latched: bool


@dataclass(frozen=True)
class SelectionResult:
    winner: int | None
    cannot_certify: bool
    scores: dict[int, float | str]
    rounded: dict[int, Decimal | None]
    eligible: dict[int, bool]


def round_half_even_6dp(value: float) -> Decimal:
    return Decimal(str(value)).quantize(SIX_DP, rounding=ROUND_HALF_EVEN)


def select_winner(outcomes: Sequence[VariantOutcome]) -> SelectionResult:
    scores: dict[int, float | str] = {}
    rounded: dict[int, Decimal | None] = {}
    eligible: dict[int, bool] = {}
    for outcome in outcomes:
        score = sharpe(outcome.returns)
        scores[outcome.number] = score
        can_win = (not outcome.kill_latched and not outcome.funding_latched
                   and score != UNDEFINED)
        eligible[outcome.number] = can_win
        rounded[outcome.number] = round_half_even_6dp(score) if can_win else None
    best: tuple[Decimal, int] | None = None
    for outcome in outcomes:  # grid order: a tie keeps the earlier variant
        value = rounded[outcome.number]
        if value is None:
            continue
        if best is None or value > best[0]:
            best = (value, outcome.number)
    winner = best[1] if best is not None else None
    return SelectionResult(winner, winner is None, scores, rounded, eligible)