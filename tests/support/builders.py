"""Builders for tests: config files, inputs files and a wired session runner."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Mapping

from trada import __version__
from trada.broker.simulated import SimulatedBroker
from trada.certificate import basic_certificate_check
from trada.clock import FixedClock, WeekdayCalendar
from trada.config import Limits, load_config, load_limits, TradaConfig
from trada.journal import Journal
from trada.models import AccountSnapshot, OrderIntent, Position
from trada.session import SessionRunner
from trada.signals import (FileSignalSource, NullOverlay, OverlaySource, SessionInputsFile,
                           StaticMarketData)
from trada.state import StateDir


UTC = timezone.utc


FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


FIXTURE_CONFIG = FIXTURES / "config" / "trada.toml"


FIXTURE_LIMITS = FIXTURES / "config" / "limits.toml"


BASIC_INPUTS = FIXTURES / "inputs" / "basic.json"


NOW = datetime(2026, 12, 7, 14, 40, tzinfo=UTC)


BASIC_WEIGHTS = {"AAA": "0.20", "BBB": "0.20", "CCC": "0.05"}


BASIC_PRICES = {"AAA": "101.25", "BBB": "48.10", "CCC": "20.00"}


def D(value: Any) -> Decimal:
    return Decimal(str(value))


def _replace_keys(text: str, overrides: Mapping[str, str]) -> str:
    for key, value in overrides.items():
        pattern = re.compile(rf"^(#\s*)?{re.escape(key)}\s*=.*$", re.MULTILINE)
        if not pattern.search(text):
            raise KeyError(f"key {key} not in the fixture file")
        text = pattern.sub(f"{key} = {value}", text, count=1)
    return text


def write_config(directory: Path, *, config: Mapping[str, str] | None = None,
                 limits: Mapping[str, str] | None = None) -> Path:
    """Copy the fixture config into ``directory`` with key overrides (TOML values)."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "trada.toml").write_text(_replace_keys(FIXTURE_CONFIG.read_text(), config or {}))
    (directory / "limits.toml").write_text(_replace_keys(FIXTURE_LIMITS.read_text(), limits or {}))
    return directory / "trada.toml"


def write_inputs(path: Path, *, weights: Mapping[str, str] | None = None,
                 prices: Mapping[str, str] | None = None,
                 weights_as_of: str = "2026-12-04T21:00:00Z",
                 prices_as_of: str = "2026-12-07T14:38:00Z") -> Path:
    doc = {
        "schema": "trada/session-inputs/1",
        "weights": {"as_of": weights_as_of, "source": "fixture",
                    "values": dict(BASIC_WEIGHTS if weights is None else weights)},
        "prices": {s: {"price": p, "as_of": prices_as_of}
                   for s, p in (BASIC_PRICES if prices is None else prices).items()},
    }
    path.write_text(json.dumps(doc, indent=1))
    return path


class ListAlertSink:
    def __init__(self, journal: Journal | None = None) -> None:
        self.journal = journal
        self.sent: list[tuple[str, str]] = []

    def send(self, kind: str, message: str, *, session_id: str | None = None,
             journal: bool = True) -> None:
        self.sent.append((kind, message))
        if journal and self.journal is not None:
            self.journal.append("alert", {"kind": kind, "message": message}, session_id=session_id)


@dataclass
class Env:
    root: Path
    state: StateDir
    config: TradaConfig
    limits: Limits
    limits_hash: str
    clock: FixedClock
    journal_clock: FixedClock
    journal: Journal
    sim: SimulatedBroker
    inputs_path: Path
    alerts: ListAlertSink
    broker: Any = None
    certificate_check: Any = basic_certificate_check
    calendar: Any = field(default_factory=WeekdayCalendar)

    def runner(self, broker: Any = None, inputs_path: Path | None = None,
               overlay: OverlaySource | None = None) -> SessionRunner:
        inputs = SessionInputsFile(inputs_path or self.inputs_path)
        market = StaticMarketData(inputs)
        self.sim.market_data = market
        return SessionRunner(
            config=self.config, limits=self.limits, limits_hash=self.limits_hash,
            state=self.state, journal=self.journal,
            broker=broker or self.broker or self.sim, market_data=market,
            signal_source=FileSignalSource(inputs), overlay=NullOverlay() if overlay is None else overlay,
            certificate_check=self.certificate_check, calendar=self.calendar, clock=self.clock,
            alerts=self.alerts, package_version=__version__, code_commit="test")

    def records(self, record_type: str | None = None) -> list[dict[str, Any]]:
        records = self.journal.records()
        if record_type is None:
            return records
        return [r for r in records if r["type"] == record_type]

    @property
    def kill_engaged(self) -> bool:
        import os
        return os.path.lexists(self.state.kill_path)


def make_env(tmp_path: Path, *, config: Mapping[str, str] | None = None,
             limits: Mapping[str, str] | None = None, weights: Mapping[str, str] | None = None,
             prices: Mapping[str, str] | None = None, now: datetime = NOW) -> Env:
    config_path = write_config(tmp_path / "config", config=config, limits=limits)
    cfg = load_config(config_path)
    lim, lim_hash = load_limits(cfg.limits_path)
    state_path = tmp_path / "state"
    state_path.mkdir()
    state = StateDir(state_path)
    clock = FixedClock(now)
    journal_clock = FixedClock(now)
    journal = Journal(state.journal_dir, journal_clock)
    inputs_path = write_inputs(tmp_path / "inputs.json", weights=weights, prices=prices)
    market = StaticMarketData(SessionInputsFile(inputs_path))
    assert cfg.broker.simulated is not None
    sim = SimulatedBroker(state.sim_broker_path, starting_cash=cfg.broker.simulated.starting_cash,
                          slippage_bps=cfg.broker.simulated.slippage_bps, market_data=market,
                          clock=clock)
    return Env(tmp_path, state, cfg, lim, lim_hash, clock, journal_clock, journal, sim,
               inputs_path, ListAlertSink(journal))


def fixture_limits(**overrides: Any) -> Limits:
    limits, _ = load_limits(FIXTURE_LIMITS)
    values = {**limits.__dict__, **overrides}
    return Limits(**values)


def account(equity: Any = "100000", cash: Any = None, last_close: Any = None) -> AccountSnapshot:
    eq = D(equity)
    return AccountSnapshot(eq, D(cash) if cash is not None else eq,
                           D(last_close) if last_close is not None else eq, "active", False, NOW)


def order(symbol: str, side: str, qty: Any, *, order_type: str = "market",
          ref: Any = "100", limit_price: Any = None) -> OrderIntent:
    return OrderIntent(symbol, side, D(qty), order_type, "day",
                       None if limit_price is None else D(limit_price), D(ref))


def position(symbol: str, qty: Any, price: Any) -> Position:
    return Position(symbol, D(qty), D(price))


Callback = Callable[..., Any]


def halts(env):
    return [r["data"]["reason"] for r in env.records("halt")]
