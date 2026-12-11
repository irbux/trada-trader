"""Strict loaders for ``trada.toml`` and ``limits.toml``.

An unknown key, a missing key or a wrong type is an error. No limit has a
default in code.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from pathlib import Path, PurePosixPath
from typing import Any
from zoneinfo import ZoneInfo

from trada.canonical import sha256_tag
from trada.clock import parse_ts
from trada.models import ORDER_TYPES, Mode, is_valid_symbol

SCHEMA_VERSION = 1
MAX_CERTIFICATE_AGE_DAYS = 90
TIMES_IN_FORCE = ("day", "gtc")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ConfigError(ValueError):
    """The config or the limits file is not valid."""


@dataclass(frozen=True)
class SimulatedBrokerConfig:
    starting_cash: Decimal
    slippage_bps: Decimal
    fixed_now: datetime | None


@dataclass(frozen=True)
class BrokerConfig:
    kind: str
    max_consecutive_errors: int
    retry_delay_seconds: Decimal
    order_timeout_seconds: Decimal
    simulated: SimulatedBrokerConfig | None


@dataclass(frozen=True)
class SessionConfig:
    timezone: str
    window_start: time
    window_end: time
    max_plan_age_seconds: int
    order_type: str
    time_in_force: str


@dataclass(frozen=True)
class FreshnessConfig:
    max_price_age_seconds: int
    max_weights_age_seconds: int


@dataclass(frozen=True)
class ReconciliationConfig:
    cash_tolerance: Decimal


@dataclass(frozen=True)
class CertificateConfig:
    file: str
    max_age_days: int


@dataclass(frozen=True)
class StatusConfig:
    last_sessions: int


@dataclass(frozen=True)
class TradaConfig:
    path: Path
    config_hash: str
    mode: Mode
    limits_path: Path
    broker: BrokerConfig
    session: SessionConfig
    freshness: FreshnessConfig
    reconciliation: ReconciliationConfig
    certificate: CertificateConfig
    status: StatusConfig
    sizing: SizingConfig | None = None
    strategy: StrategyConfig | None = None


@dataclass(frozen=True)
class Limits:
    allowed_symbols: tuple[str, ...]
    allowed_order_types: tuple[str, ...]
    max_order_notional: Decimal
    max_orders_per_session: int
    max_turnover_per_session: Decimal
    max_weight_per_symbol: Decimal
    max_gross_exposure: Decimal
    min_cash_buffer: Decimal
    daily_loss_limit: Decimal
    max_drawdown_from_peak: Decimal
    max_price_deviation: Decimal
    buy_reserve: Decimal


@dataclass(frozen=True)
class SizingConfig:
    headroom: Decimal
    rebalance_band: Decimal
    min_order_notional_usd: Decimal
    share_mode: str
    quantity_step: Decimal


@dataclass(frozen=True)
class StrategyConfig:
    source: str
    prereg: str
    lookback_sessions: int
    top_k: int


class _Table:
    """Takes keys out of a TOML table and refuses what is left over."""

    def __init__(self, data: Any, where: str) -> None:
        if not isinstance(data, dict):
            raise ConfigError(f"{where}: must be a table")
        self._data = dict(data)
        self._where = where

    def _name(self, key: str) -> str:
        return f"{self._where}.{key}" if self._where else key

    def _take(self, key: str, optional: bool = False) -> Any:
        if key not in self._data:
            if optional:
                return None
            raise ConfigError(f"missing key: {self._name(key)}")
        return self._data.pop(key)

    def table(self, key: str, optional: bool = False) -> "_Table | None":
        value = self._take(key, optional)
        if value is None:
            return None
        return _Table(value, self._name(key))

    def string(self, key: str, optional: bool = False) -> str | None:
        value = self._take(key, optional)
        if value is None and optional:
            return None
        if not isinstance(value, str) or not value:
            raise ConfigError(f"{self._name(key)}: must be a non-empty string")
        return value

    def integer(self, key: str) -> int:
        value = self._take(key)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ConfigError(f"{self._name(key)}: must be an integer")
        return value

    def number(self, key: str) -> Decimal:
        value = self._take(key)
        if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
            raise ConfigError(f"{self._name(key)}: must be a number")
        result = Decimal(value)
        if not result.is_finite():
            raise ConfigError(f"{self._name(key)}: must be finite")
        return result

    def string_list(self, key: str) -> tuple[str, ...]:
        value = self._take(key)
        if not isinstance(value, list) or not all(isinstance(v, str) and v for v in value):
            raise ConfigError(f"{self._name(key)}: must be a list of strings")
        if len(set(value)) != len(value):
            raise ConfigError(f"{self._name(key)}: has a duplicate value")
        return tuple(value)

    def done(self) -> None:
        if self._data:
            names = ", ".join(sorted(self._name(k) for k in self._data))
            raise ConfigError(f"unknown key: {names}")


def _read_toml(path: Path) -> tuple[dict[str, Any], str]:
    try:
        raw = path.read_bytes()
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc.strerror or exc}") from exc
    try:
        data = tomllib.loads(raw.decode("utf-8"), parse_float=Decimal)
    except (UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{path}: not valid TOML: {exc}") from exc
    return data, sha256_tag(raw)


def _check_schema(table: _Table) -> None:
    version = table.integer("schema_version")
    if version != SCHEMA_VERSION:
        raise ConfigError(f"schema_version must be {SCHEMA_VERSION}, got {version}")


def _range(name: str, value: Decimal | int, *, gt: Any = None, ge: Any = None,
           lt: Any = None, le: Any = None) -> None:
    if gt is not None and not value > gt:
        raise ConfigError(f"{name}: must be > {gt}, got {value}")
    if ge is not None and not value >= ge:
        raise ConfigError(f"{name}: must be >= {ge}, got {value}")
    if lt is not None and not value < lt:
        raise ConfigError(f"{name}: must be < {lt}, got {value}")
    if le is not None and not value <= le:
        raise ConfigError(f"{name}: must be <= {le}, got {value}")


def _hhmm(name: str, value: str) -> time:
    match = _HHMM.fullmatch(value)
    if not match:
        raise ConfigError(f"{name}: must be HH:MM, got {value!r}")
    return time(int(match.group(1)), int(match.group(2)))


def _relative_path(name: str, value: str) -> str:
    pure = PurePosixPath(value)
    if pure.is_absolute() or ".." in pure.parts:
        raise ConfigError(f"{name}: must be a relative path without '..', got {value!r}")
    return value


def resolve_config_path(selected: str | None, repo_dir: str | Path) -> Path:
    """One config lookup rule for init, preview, snapshot and run (ruling L-9, SME 5).

    The explicit ``--config`` wins, then ``TRADA_CONFIG``, then the shipped
    ``config/trada.toml`` beside the registration repo. Every real-data command
    resolves the same default when neither selector is set.
    """
    import os
    chosen = selected or os.environ.get("TRADA_CONFIG")
    if chosen:
        return Path(chosen)
    return Path(repo_dir) / "config" / "trada.toml"


def load_config(path: str | Path) -> TradaConfig:
    config_path = Path(path)
    data, config_hash = _read_toml(config_path)
    root = _Table(data, "")
    _check_schema(root)

    mode_text = root.string("mode")
    try:
        mode = Mode(mode_text)
    except ValueError as exc:
        raise ConfigError(f"mode: must be 'dry-run' or 'paper', got {mode_text!r}") from exc
    limits_file = _relative_path("limits_file", root.string("limits_file"))  # type: ignore[arg-type]

    broker_t = root.table("broker")
    assert broker_t is not None
    kind = broker_t.string("kind")
    assert kind is not None
    max_errors = broker_t.integer("max_consecutive_errors")
    _range("broker.max_consecutive_errors", max_errors, ge=1)
    retry_delay = broker_t.number("retry_delay_seconds")
    _range("broker.retry_delay_seconds", retry_delay, gt=0)
    order_timeout = broker_t.number("order_timeout_seconds")
    _range("broker.order_timeout_seconds", order_timeout, gt=0)
    sim_t = broker_t.table("simulated", optional=True)
    simulated: SimulatedBrokerConfig | None = None
    if sim_t is not None:
        starting_cash = sim_t.number("starting_cash")
        _range("broker.simulated.starting_cash", starting_cash, gt=0)
        slippage = sim_t.number("slippage_bps")
        _range("broker.simulated.slippage_bps", slippage, ge=0, lt=10000)
        fixed_text = sim_t.string("fixed_now", optional=True)
        fixed_now = None
        if fixed_text is not None:
            try:
                fixed_now = parse_ts(fixed_text)
            except ValueError as exc:
                raise ConfigError(f"broker.simulated.fixed_now: {exc}") from exc
        sim_t.done()
        simulated = SimulatedBrokerConfig(starting_cash, slippage, fixed_now)
    broker_t.done()
    if kind == "simulated" and simulated is None:
        raise ConfigError("missing key: broker.simulated (required for kind 'simulated')")
    if kind != "simulated" and simulated is not None:
        raise ConfigError("broker.simulated is allowed only with kind 'simulated'")
    broker = BrokerConfig(kind, max_errors, retry_delay, order_timeout, simulated)

    session_t = root.table("session")
    assert session_t is not None
    tz_name = session_t.string("timezone")
    assert tz_name is not None
    try:
        ZoneInfo(tz_name)
    except Exception as exc:  # ZoneInfoNotFoundError, ValueError
        raise ConfigError(f"session.timezone: unknown time zone {tz_name!r}") from exc
    window_start = _hhmm("session.window_start", session_t.string("window_start"))  # type: ignore[arg-type]
    window_end = _hhmm("session.window_end", session_t.string("window_end"))  # type: ignore[arg-type]
    if not window_start < window_end:
        raise ConfigError("session.window_start must be before session.window_end")
    max_plan_age = session_t.integer("max_plan_age_seconds")
    _range("session.max_plan_age_seconds", max_plan_age, gt=0)
    order_type = session_t.string("order_type")
    if order_type not in ORDER_TYPES:
        raise ConfigError(f"session.order_type: must be one of {ORDER_TYPES}")
    tif = session_t.string("time_in_force")
    if tif not in TIMES_IN_FORCE:
        raise ConfigError(f"session.time_in_force: must be one of {TIMES_IN_FORCE}")
    session_t.done()
    session = SessionConfig(tz_name, window_start, window_end, max_plan_age, order_type, tif)  # type: ignore[arg-type]

    fresh_t = root.table("freshness")
    assert fresh_t is not None
    max_price_age = fresh_t.integer("max_price_age_seconds")
    _range("freshness.max_price_age_seconds", max_price_age, gt=0)
    max_weights_age = fresh_t.integer("max_weights_age_seconds")
    _range("freshness.max_weights_age_seconds", max_weights_age, gt=0)
    fresh_t.done()

    recon_t = root.table("reconciliation")
    assert recon_t is not None
    cash_tolerance = recon_t.number("cash_tolerance")
    _range("reconciliation.cash_tolerance", cash_tolerance, ge=0)
    recon_t.done()

    cert_t = root.table("certificate")
    assert cert_t is not None
    cert_file = _relative_path("certificate.file", cert_t.string("file"))  # type: ignore[arg-type]
    max_age_days = cert_t.integer("max_age_days")
    _range("certificate.max_age_days", max_age_days, gt=0, le=MAX_CERTIFICATE_AGE_DAYS)
    cert_t.done()

    status_t = root.table("status")
    assert status_t is not None
    last_sessions = status_t.integer("last_sessions")
    _range("status.last_sessions", last_sessions, ge=1)
    status_t.done()

    sizing: SizingConfig | None = None
    sizing_t = root.table("sizing", optional=True)
    if sizing_t is not None:
        headroom = sizing_t.number("headroom")
        _range("sizing.headroom", headroom, ge=0, lt=1)
        band = sizing_t.number("rebalance_band")
        _range("sizing.rebalance_band", band, gt=0, lt=1)
        min_notional = sizing_t.number("min_order_notional_usd")
        _range("sizing.min_order_notional_usd", min_notional, gt=0)
        share_mode = sizing_t.string("share_mode")
        if share_mode not in ("fractional", "whole"):
            raise ConfigError("sizing.share_mode must be 'fractional' or 'whole' (one value, no list)")
        sizing_t.done()
        step = Decimal("0.000001") if share_mode == "fractional" else Decimal(1)
        sizing = SizingConfig(headroom, band, min_notional, share_mode, step)

    strategy: StrategyConfig | None = None
    strategy_t = root.table("strategy", optional=True)
    if strategy_t is not None:
        source = strategy_t.string("source")
        if source not in ("file", "strategy"):
            raise ConfigError("strategy.source must be 'file' or 'strategy'")
        prereg = strategy_t.string("prereg")
        lookback = strategy_t.integer("lookback_sessions")
        _range("strategy.lookback_sessions", lookback, ge=1)
        top_k = strategy_t.integer("top_k")
        _range("strategy.top_k", top_k, ge=1)
        strategy_t.done()
        strategy = StrategyConfig(source, prereg, lookback, top_k)

    root.done()
    return TradaConfig(
        path=config_path,
        config_hash=config_hash,
        mode=mode,
        limits_path=config_path.parent / limits_file,
        broker=broker,
        session=session,
        freshness=FreshnessConfig(max_price_age, max_weights_age),
        reconciliation=ReconciliationConfig(cash_tolerance),
        certificate=CertificateConfig(cert_file, max_age_days),
        status=StatusConfig(last_sessions),
        sizing=sizing,
        strategy=strategy,
    )


def load_limits(path: str | Path) -> tuple[Limits, str]:
    """Load ``limits.toml``. Return the limits and ``limits_hash``."""
    data, limits_hash = _read_toml(Path(path))
    root = _Table(data, "")
    _check_schema(root)
    t = root.table("limits")
    assert t is not None

    symbols = t.string_list("allowed_symbols")
    for symbol in symbols:
        if not is_valid_symbol(symbol):
            raise ConfigError(f"limits.allowed_symbols: not a valid symbol: {symbol!r}")
    order_types = t.string_list("allowed_order_types")
    for order_type in order_types:
        if order_type not in ORDER_TYPES:
            raise ConfigError(f"limits.allowed_order_types: unknown order type {order_type!r}")

    max_order_notional = t.number("max_order_notional")
    _range("limits.max_order_notional", max_order_notional, gt=0)
    max_orders = t.integer("max_orders_per_session")
    _range("limits.max_orders_per_session", max_orders, ge=0)
    turnover = t.number("max_turnover_per_session")
    _range("limits.max_turnover_per_session", turnover, gt=0, le=2)
    weight = t.number("max_weight_per_symbol")
    _range("limits.max_weight_per_symbol", weight, gt=0, le=1)
    gross = t.number("max_gross_exposure")
    _range("limits.max_gross_exposure", gross, gt=0, le=1)
    cash_buffer = t.number("min_cash_buffer")
    _range("limits.min_cash_buffer", cash_buffer, ge=0, lt=1)
    daily_loss = t.number("daily_loss_limit")
    _range("limits.daily_loss_limit", daily_loss, gt=0, lt=1)
    drawdown = t.number("max_drawdown_from_peak")
    _range("limits.max_drawdown_from_peak", drawdown, gt=0, lt=1)
    price_deviation = t.number("max_price_deviation")
    _range("limits.max_price_deviation", price_deviation, gt=0, le=Decimal("0.05"))
    buy_reserve = t.number("buy_reserve")
    _range("limits.buy_reserve", buy_reserve, ge=0, lt=1)
    t.done()
    root.done()
    limits = Limits(
        allowed_symbols=symbols,
        allowed_order_types=order_types,
        max_order_notional=max_order_notional,
        max_orders_per_session=max_orders,
        max_turnover_per_session=turnover,
        max_weight_per_symbol=weight,
        max_gross_exposure=gross,
        min_cash_buffer=cash_buffer,
        daily_loss_limit=daily_loss,
        max_drawdown_from_peak=drawdown,
        max_price_deviation=price_deviation,
        buy_reserve=buy_reserve,
    )
    return limits, limits_hash
