"""Frozen data types shared by the trader core."""

from __future__ import annotations

import enum
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Mapping

from trada.canonical import hash_canonical

SYMBOL_RE = re.compile(r"^[A-Z][A-Z0-9.]{0,9}$")
PLAN_SCHEMA = "trada/plan/1"
FINAL_ORDER_STATES = frozenset({"filled", "canceled", "rejected", "expired"})
ORDER_TYPES = ("market", "limit")
SIDES = ("buy", "sell")


class Mode(str, enum.Enum):
    DRY_RUN = "dry-run"
    PAPER = "paper"
    LIVE = "live"

    @property
    def rank(self) -> int:
        return {"dry-run": 0, "paper": 1, "live": 2}[self.value]


class Outcome(str, enum.Enum):
    CLEAN = "CLEAN"
    NO_CHANGE = "NO_CHANGE"
    HALTED = "HALTED"
    ALREADY_DONE = "ALREADY_DONE"
    DRY_RUN_CLEAN = "DRY_RUN_CLEAN"
    DRY_RUN_BLOCKED = "DRY_RUN_BLOCKED"


class ExitCode(enum.IntEnum):
    OK = 0
    INTERNAL = 1
    CERTIFY_RESERVED = 2
    BLOCKED = 3
    KILL_SWITCH = 4
    JOURNAL_INVALID = 5
    STATE_DIR = 6
    DATA = 7
    USAGE = 64


def is_valid_symbol(symbol: object) -> bool:
    return isinstance(symbol, str) and SYMBOL_RE.fullmatch(symbol) is not None


@dataclass(frozen=True)
class Quote:
    price: Decimal
    as_of: datetime


@dataclass(frozen=True)
class Position:
    symbol: str
    qty: Decimal
    price: Decimal


@dataclass(frozen=True)
class AccountSnapshot:
    """Broker account state. It has no account id field on purpose."""

    equity: Decimal
    cash: Decimal
    last_close_equity: Decimal
    status: str
    trading_blocked: bool
    as_of: datetime


@dataclass(frozen=True)
class BrokerClock:
    timestamp: datetime
    is_open: bool


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    side: str
    qty: Decimal
    order_type: str
    time_in_force: str
    limit_price: Decimal | None
    reference_price: Decimal

    def to_body(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "side": self.side,
            "qty": self.qty,
            "order_type": self.order_type,
            "time_in_force": self.time_in_force,
            "limit_price": self.limit_price,
            "reference_price": self.reference_price,
        }


@dataclass(frozen=True)
class OrderRequest:
    client_order_id: str
    symbol: str
    side: str
    qty: Decimal
    order_type: str
    time_in_force: str
    limit_price: Decimal | None = None


@dataclass(frozen=True)
class BrokerOrder:
    client_order_id: str
    broker_order_id: str
    symbol: str
    side: str
    qty: Decimal
    order_type: str
    time_in_force: str
    limit_price: Decimal | None
    status: str
    filled_qty: Decimal
    filled_avg_price: Decimal | None
    submitted_at: datetime

    @property
    def is_final(self) -> bool:
        return self.status in FINAL_ORDER_STATES

    def to_data(self) -> dict[str, Any]:
        return {
            "client_order_id": self.client_order_id,
            "broker_order_id": self.broker_order_id,
            "symbol": self.symbol,
            "side": self.side,
            "qty": self.qty,
            "order_type": self.order_type,
            "time_in_force": self.time_in_force,
            "limit_price": self.limit_price,
            "status": self.status,
            "filled_qty": self.filled_qty,
            "filled_avg_price": self.filled_avg_price,
        }


@dataclass(frozen=True)
class BaseWeights:
    weights: Mapping[str, Decimal]
    as_of: datetime
    source: str
    identity: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class OverlayResult:
    multiplier: Decimal
    run_id: str | None
    reason: str
    decision_as_of: datetime | None = None


@dataclass(frozen=True)
class Breach:
    rule: str
    limit: str
    scope: str  # "order", "plan" or "account"
    symbol: str | None
    observed: Any
    allowed: Any

    def to_data(self) -> dict[str, Any]:
        return {
            "rule": self.rule,
            "limit": self.limit,
            "scope": self.scope,
            "symbol": self.symbol,
            "observed": self.observed,
            "allowed": self.allowed,
        }


@dataclass(frozen=True)
class RuleReport:
    breaches: tuple[Breach, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.breaches


@dataclass(frozen=True)
class Plan:
    """An order plan. ``plan_hash`` covers the plan body. The mode is not in it."""

    session_date: date
    orders: tuple[OrderIntent, ...]
    limits_hash: str
    equity: Decimal
    cash: Decimal
    positions: tuple[tuple[str, Decimal], ...] = field(default=())

    def body(self) -> dict[str, Any]:
        return {
            "schema": PLAN_SCHEMA,
            "session_date": self.session_date.isoformat(),
            "orders": [order.to_body() for order in self.orders],
            "limits_hash": self.limits_hash,
            "equity": self.equity,
            "cash": self.cash,
            "positions": {symbol: qty for symbol, qty in self.positions},
        }

    @property
    def plan_hash(self) -> str:
        return hash_canonical(self.body())

    def client_order_id(self, order: OrderIntent) -> str:
        return client_order_id(self.session_date, order.symbol, self.plan_hash)

    def client_order_ids(self) -> dict[str, str]:
        return {order.symbol: self.client_order_id(order) for order in self.orders}


def client_order_id(session_day: date, symbol: str, plan_hash: str) -> str:
    """``td-<YYYYMMDD>-<SYMBOL>-<first 16 hex characters of plan_hash>``."""
    digest = plan_hash.split(":", 1)[-1]
    value = f"td-{session_day:%Y%m%d}-{symbol}-{digest[:16]}"
    if len(value) > 39:
        raise ValueError(f"client_order_id is longer than 39 characters: {value}")
    return value
