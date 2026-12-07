"""Broker protocol, the read-only wrapper and broker errors.

The interface has no cancel method and no account id in trada-0003.
"""

from __future__ import annotations

from datetime import datetime
from typing import Mapping, Protocol, Sequence

from trada.models import AccountSnapshot, BrokerClock, BrokerOrder, OrderRequest, Position


class BrokerError(Exception):
    """Base broker error."""


class BrokerUnavailable(BrokerError):
    """The result is unknown. A retry is allowed."""


class BrokerRejected(BrokerError):
    """The broker refused the request. This is final."""


class DuplicateClientOrderId(BrokerRejected):
    """The broker has an order with this client_order_id already."""


class SubmissionForbidden(BrokerError):
    """This broker object must not submit orders."""


class Broker(Protocol):
    kind: str

    def get_clock(self) -> BrokerClock: ...

    def get_account(self) -> AccountSnapshot: ...

    def get_positions(self) -> Mapping[str, Position]: ...

    def list_orders(self, *, since: datetime, open_only: bool = False) -> Sequence[BrokerOrder]: ...

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None: ...

    def submit_order(self, request: OrderRequest) -> BrokerOrder: ...


class ReadOnlyBroker:
    """Passes the 5 read methods through. ``submit_order`` raises ``SubmissionForbidden``."""

    def __init__(self, broker: Broker) -> None:
        self._broker = broker
        self.kind = broker.kind

    def get_clock(self) -> BrokerClock:
        return self._broker.get_clock()

    def get_account(self) -> AccountSnapshot:
        return self._broker.get_account()

    def get_positions(self) -> Mapping[str, Position]:
        return self._broker.get_positions()

    def list_orders(self, *, since: datetime, open_only: bool = False) -> Sequence[BrokerOrder]:
        return self._broker.list_orders(since=since, open_only=open_only)

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        return self._broker.get_order_by_client_id(client_order_id)

    def submit_order(self, request: OrderRequest) -> BrokerOrder:
        raise SubmissionForbidden("the dry run cannot submit orders")
