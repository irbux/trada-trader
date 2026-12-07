"""Broker interface and the broker factory. The only broker kind is ``simulated``."""

from __future__ import annotations

from trada.broker.base import (
    Broker,
    BrokerError,
    BrokerRejected,
    BrokerUnavailable,
    DuplicateClientOrderId,
    ReadOnlyBroker,
    SubmissionForbidden,
)
from trada.broker.simulated import SimulatedBroker
from trada.clock import Clock
from trada.config import ConfigError, TradaConfig
from trada.signals import MarketData
from trada.state import StateDir

SUPPORTED_KINDS = ("simulated",)

__all__ = [
    "Broker", "BrokerError", "BrokerRejected", "BrokerUnavailable", "DuplicateClientOrderId",
    "ReadOnlyBroker", "SimulatedBroker", "SubmissionForbidden", "SUPPORTED_KINDS", "make_broker",
]


def make_broker(config: TradaConfig, *, state: StateDir, market_data: MarketData,
                clock: Clock) -> Broker:
    """Build the broker from the config. Accept the kind ``simulated`` only."""
    kind = config.broker.kind
    if kind not in SUPPORTED_KINDS:
        raise ConfigError(f"broker.kind {kind!r} is not supported; trada-0003 has 'simulated' only")
    sim = config.broker.simulated
    if sim is None:
        raise ConfigError("broker.simulated is missing")
    return SimulatedBroker(state.sim_broker_path, starting_cash=sim.starting_cash,
                           slippage_bps=sim.slippage_bps, market_data=market_data, clock=clock)
