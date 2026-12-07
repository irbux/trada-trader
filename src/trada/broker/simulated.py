"""A deterministic simulated broker. No random value; time comes from the injected clock.

State lives in ``STATE_DIR/sim-broker.json``, written with a temporary file and
``rename``, so two CLI runs see the same account. Test controls have the prefix
``sim_``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from trada.broker.base import BrokerRejected, DuplicateClientOrderId
from trada.canonical import canonical_dumps
from trada.clock import Clock, format_ts, parse_ts
from trada.models import (
    AccountSnapshot,
    BrokerClock,
    BrokerOrder,
    OrderRequest,
    Position,
    is_valid_symbol,
)
from trada.signals import MarketData

SIM_SCHEMA = "trada/sim-broker/1"
ZERO = Decimal(0)
ONE = Decimal(1)
BPS = Decimal(10000)


class SimulatedBroker:
    kind = "simulated"

    def __init__(self, state_file: str | Path, *, starting_cash: Decimal, slippage_bps: Decimal,
                 market_data: MarketData, clock: Clock) -> None:
        self.state_file = Path(state_file)
        self.starting_cash = Decimal(starting_cash)
        self.slippage_bps = Decimal(slippage_bps)
        self.market_data = market_data
        self.clock = clock
        # The state file is read at the first use, not here: the runner takes
        # the session lock first and then calls ``refresh``.
        self._cached: dict[str, Any] | None = None

    @property
    def _state(self) -> dict[str, Any]:
        if self._cached is None:
            self._cached = self._load()
        return self._cached

    def refresh(self) -> None:
        """Forget the cached state. The next call reads ``sim-broker.json`` again."""
        self._cached = None

    # ----- state file -----

    def _fresh_state(self) -> dict[str, Any]:
        return {
            "schema": SIM_SCHEMA,
            "cash": self.starting_cash,
            "last_close_equity": self.starting_cash,
            "positions": {},
            "last_prices": {},
            "price_overrides": {},
            "orders": [],
            "next_order_number": 1,
            "fill_fraction": ONE,
            "partial_final": True,
        }

    def _load(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return self._fresh_state()
        doc = json.loads(self.state_file.read_text("utf-8"))
        if doc.get("schema") != SIM_SCHEMA:
            raise ValueError("sim-broker.json has an unknown schema")
        dec = Decimal
        return {
            "schema": SIM_SCHEMA,
            "cash": dec(doc["cash"]),
            "last_close_equity": dec(doc["last_close_equity"]),
            "positions": {s: dec(q) for s, q in doc["positions"].items()},
            "last_prices": {s: dec(p) for s, p in doc["last_prices"].items()},
            "price_overrides": {s: dec(p) for s, p in doc["price_overrides"].items()},
            "orders": [self._order_from_json(o) for o in doc["orders"]],
            "next_order_number": int(doc["next_order_number"]),
            "fill_fraction": dec(doc["fill_fraction"]),
            "partial_final": bool(doc["partial_final"]),
        }

    @staticmethod
    def _order_from_json(o: dict[str, Any]) -> BrokerOrder:
        dec = Decimal
        return BrokerOrder(
            client_order_id=o["client_order_id"], broker_order_id=o["broker_order_id"],
            symbol=o["symbol"], side=o["side"], qty=dec(o["qty"]), order_type=o["order_type"],
            time_in_force=o["time_in_force"],
            limit_price=None if o["limit_price"] is None else dec(o["limit_price"]),
            status=o["status"], filled_qty=dec(o["filled_qty"]),
            filled_avg_price=None if o["filled_avg_price"] is None else dec(o["filled_avg_price"]),
            submitted_at=parse_ts(o["submitted_at"]),
        )

    def _save(self) -> None:
        doc = dict(self._state)
        doc["orders"] = [dict(o.to_data(), submitted_at=o.submitted_at) for o in self._state["orders"]]
        data = (canonical_dumps(doc) + "\n").encode("utf-8")
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
        try:
            os.write(fd, data)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self.state_file)

    # ----- prices -----

    def _price(self, symbol: str) -> Decimal | None:
        if symbol in self._state["price_overrides"]:
            return self._state["price_overrides"][symbol]
        quote = self.market_data.quotes([symbol]).get(symbol)
        if quote is not None:
            return quote.price
        return self._state["last_prices"].get(symbol)

    def _equity(self) -> Decimal:
        equity = self._state["cash"]
        for symbol, qty in self._state["positions"].items():
            price = self._price(symbol)
            equity += qty * (price if price is not None else ZERO)
        return equity

    # ----- Broker protocol -----

    def get_clock(self) -> BrokerClock:
        return BrokerClock(self.clock.now(), True)

    def get_account(self) -> AccountSnapshot:
        return AccountSnapshot(
            equity=self._equity(), cash=self._state["cash"],
            last_close_equity=self._state["last_close_equity"], status="active",
            trading_blocked=False, as_of=self.clock.now(),
        )

    def get_positions(self) -> Mapping[str, Position]:
        out: dict[str, Position] = {}
        for symbol, qty in sorted(self._state["positions"].items()):
            if qty == ZERO:
                continue
            price = self._price(symbol)
            out[symbol] = Position(symbol, qty, price if price is not None else ZERO)
        return out

    def list_orders(self, *, since: datetime, open_only: bool = False) -> Sequence[BrokerOrder]:
        return [o for o in self._state["orders"]
                if o.submitted_at >= since and (not open_only or not o.is_final)]

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        for order in self._state["orders"]:
            if order.client_order_id == client_order_id:
                return order
        return None

    def submit_order(self, request: OrderRequest) -> BrokerOrder:
        if self.get_order_by_client_id(request.client_order_id) is not None:
            raise DuplicateClientOrderId(f"duplicate client_order_id {request.client_order_id}")
        if not is_valid_symbol(request.symbol):
            raise BrokerRejected(f"invalid symbol {request.symbol!r}")
        price = self._price(request.symbol)
        if price is None:
            raise BrokerRejected(f"unknown symbol {request.symbol}")
        if not request.qty > ZERO:
            raise BrokerRejected("quantity must be above 0")
        if request.side not in ("buy", "sell"):
            raise BrokerRejected(f"unknown side {request.side!r}")
        if request.order_type not in ("market", "limit"):
            raise BrokerRejected(f"unknown order type {request.order_type!r}")
        if request.order_type == "limit" and (request.limit_price is None or not request.limit_price > ZERO):
            raise BrokerRejected("a limit order needs a limit price above 0")

        held = self._state["positions"].get(request.symbol, ZERO)
        fill_price = self._fill_price(request.side, price)
        if request.side == "buy" and request.qty * fill_price > self._state["cash"]:
            raise BrokerRejected("insufficient cash")
        if request.side == "sell" and request.qty > held:
            raise BrokerRejected("sell quantity is above the held quantity")

        marketable = request.order_type == "market" or (
            (request.side == "buy" and request.limit_price >= fill_price)  # type: ignore[operator]
            or (request.side == "sell" and request.limit_price <= fill_price))  # type: ignore[operator]
        number = self._state["next_order_number"]
        self._state["next_order_number"] = number + 1
        filled = ZERO
        status = "new"
        avg: Decimal | None = None
        if marketable:
            fraction = self._state["fill_fraction"]
            filled = (request.qty * fraction).to_integral_value(rounding=ROUND_FLOOR)
            if filled > request.qty:
                filled = request.qty
            if filled == request.qty:
                status = "filled"
            elif self._state["partial_final"]:
                status = "canceled"
            else:
                status = "partially_filled" if filled > ZERO else "new"
            if filled > ZERO:
                avg = fill_price
                self._apply_fill(request.symbol, request.side, filled, fill_price)
        order = BrokerOrder(
            client_order_id=request.client_order_id, broker_order_id=f"sim-{number:06d}",
            symbol=request.symbol, side=request.side, qty=request.qty,
            order_type=request.order_type, time_in_force=request.time_in_force,
            limit_price=request.limit_price, status=status, filled_qty=filled,
            filled_avg_price=avg, submitted_at=self.clock.now(),
        )
        self._state["orders"].append(order)
        self._save()
        return order

    def _fill_price(self, side: str, price: Decimal) -> Decimal:
        slip = price * self.slippage_bps / BPS
        return price + slip if side == "buy" else price - slip

    def _apply_fill(self, symbol: str, side: str, qty: Decimal, price: Decimal) -> None:
        positions = self._state["positions"]
        if side == "buy":
            positions[symbol] = positions.get(symbol, ZERO) + qty
            self._state["cash"] -= qty * price
        else:
            positions[symbol] = positions.get(symbol, ZERO) - qty
            self._state["cash"] += qty * price
        if positions[symbol] == ZERO:
            del positions[symbol]
        self._state["last_prices"][symbol] = price

    # ----- test controls -----

    def sim_set_price(self, symbol: str, price: Decimal) -> None:
        self._state["price_overrides"][symbol] = Decimal(price)
        self._save()

    def sim_adjust_cash(self, delta: Decimal) -> None:
        self._state["cash"] += Decimal(delta)
        self._save()

    def sim_adjust_position(self, symbol: str, delta: Decimal) -> None:
        positions = self._state["positions"]
        positions[symbol] = positions.get(symbol, ZERO) + Decimal(delta)
        if positions[symbol] == ZERO:
            del positions[symbol]
        self._save()

    def sim_inject_order(self, symbol: str, side: str, qty: Decimal,
                         client_order_id: str | None = None) -> BrokerOrder:
        """An order from outside the trader. It fills at once at the current price."""
        number = self._state["next_order_number"]
        cid = client_order_id or f"outside-{number:06d}"
        price = self._price(symbol)
        if price is None:
            raise BrokerRejected(f"unknown symbol {symbol}")
        self._state["next_order_number"] = number + 1
        self._apply_fill(symbol, side, Decimal(qty), price)
        order = BrokerOrder(cid, f"sim-{number:06d}", symbol, side, Decimal(qty), "market", "day",
                            None, "filled", Decimal(qty), price, self.clock.now())
        self._state["orders"].append(order)
        self._save()
        return order

    def sim_set_fill_fraction(self, fraction: Decimal, *, final: bool = True) -> None:
        """Market orders fill ``fraction`` of the quantity. ``final`` sets a canceled rest."""
        fraction = Decimal(fraction)
        if not ZERO <= fraction <= ONE:
            raise ValueError("fill fraction must be between 0 and 1")
        self._state["fill_fraction"] = fraction
        self._state["partial_final"] = final
        self._save()

    def sim_roll_day(self) -> None:
        """End the day: ``last_close_equity`` becomes the current equity."""
        self._state["last_close_equity"] = self._equity()
        self._save()

    def sim_order_count(self) -> int:
        return len(self._state["orders"])
