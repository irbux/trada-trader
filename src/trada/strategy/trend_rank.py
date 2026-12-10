"""The base rule ``trend_rank``, version 1 (design A.1).

Score = TR[a] / TR[a - L] - 1, where a is the anchor (the last session of the
month before the execution month, from the calendar via the view) and the index
counts sessions. A symbol qualifies only if its score is above 0. The first K
qualifying symbols each get floor(1 / K, 6 decimal places); a tie goes to the
ticker first in alphabetical order. Unused slots stay in cash. A documented
terminated fund gets weight 0; a missing anchor bar for an active symbol stops
the run. The rule has no state.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal, ROUND_FLOOR
from typing import Mapping

from trada.data.bars import HistoryView
from trada.strategy.base import MissingAnchorError, WarmupError, register

SIX_DP = Decimal("0.000001")
ZERO = Decimal(0)


class TrendRank:
    name = "trend_rank"
    version = 1

    def warmup_sessions(self, params: Mapping[str, int]) -> int:
        return int(params["lookback_sessions"])

    def target_weights(self, view: HistoryView, for_session: date,
                       params: Mapping[str, int]) -> Mapping[str, Decimal]:
        lookback = int(params["lookback_sessions"])
        top_k = int(params["top_k"])
        anchor = view.anchor
        if anchor is None:
            raise MissingAnchorError("the calendar gives no anchor before the execution month")
        scores: list[tuple[Decimal, str]] = []
        for symbol in view.symbols:
            if symbol in view.terminated:
                continue  # a documented termination known by the decision: weight 0
            days = view.symbol_dates(symbol)
            if anchor not in days:
                raise MissingAnchorError(f"{symbol}: no bar at the anchor {anchor.isoformat()}")
            i = days.index(anchor)
            series = view.total_return(symbol)
            if i < lookback:
                raise WarmupError(f"{symbol}: {i + 1} observations at the anchor, need {lookback + 1}")
            base = series[i - lookback]
            if base <= ZERO:
                continue
            score = series[i] / base - Decimal(1)
            if score > ZERO:
                scores.append((score, symbol))
        scores.sort(key=lambda item: (-item[0], item[1]))
        weight = (Decimal(1) / Decimal(top_k)).quantize(SIX_DP, rounding=ROUND_FLOOR)
        chosen = {symbol for _, symbol in scores[:top_k]}
        return {symbol: (weight if symbol in chosen else ZERO) for symbol in view.symbols}


register(TrendRank())