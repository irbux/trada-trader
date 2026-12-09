"""Strategy protocol, the registry and the one validated caller (design C.1).

``compute_weights`` is the only caller of a strategy. It checks the result:
universe symbols only, each weight from 0 to 1, sum at most 1, Decimal values.
A module below ``trada/strategy/`` imports no cache, engine, guard or fetch code,
and no quality or resolution code (D.8, D.9).
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Mapping, Protocol

from trada.data.bars import HistoryView

ZERO = Decimal(0)
ONE = Decimal(1)


class WarmupError(ValueError):
    """The history is too short for the strategy parameters."""


class MissingAnchorError(ValueError):
    """An active symbol has no bar at the calendar anchor; the run stops (A.1, D.6)."""


class StrategyError(ValueError):
    """A strategy returned invalid weights."""


class Strategy(Protocol):
    name: str
    version: int

    def warmup_sessions(self, params: Mapping[str, int]) -> int: ...

    def target_weights(self, view: HistoryView, for_session: date,
                       params: Mapping[str, int]) -> Mapping[str, Decimal]: ...


_REGISTRY: dict[str, Strategy] = {}


def register(strategy: Strategy) -> Strategy:
    if strategy.name in _REGISTRY:
        raise StrategyError(f"strategy {strategy.name!r} is already registered")
    _REGISTRY[strategy.name] = strategy
    return strategy


def get_strategy(name: str) -> Strategy:
    if name not in _REGISTRY:
        raise StrategyError(f"unknown strategy {name!r}")
    return _REGISTRY[name]


def compute_weights(strategy: Strategy, view: HistoryView, for_session: date,
                    params: Mapping[str, int]) -> Mapping[str, Decimal]:
    """Call the strategy and validate the weights. The only caller (D.3)."""
    weights = strategy.target_weights(view, for_session, params)
    universe = set(view.symbols)
    total = ZERO
    for symbol, weight in weights.items():
        if symbol not in universe:
            raise StrategyError(f"weight for a symbol outside the universe: {symbol}")
        if not isinstance(weight, Decimal):
            raise StrategyError(f"weight for {symbol} is not a Decimal")
        if not ZERO <= weight <= ONE:
            raise StrategyError(f"weight for {symbol} is outside [0, 1]: {weight}")
        total += weight
    if total > ONE:
        raise StrategyError(f"the weights sum to {total}, above 1")
    return weights