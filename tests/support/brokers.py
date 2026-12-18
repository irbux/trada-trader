"""Broker wrappers for tests."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Callable, Mapping, Sequence

from trada.broker.base import Broker, BrokerRejected, BrokerUnavailable
from trada.models import AccountSnapshot, BrokerClock, BrokerOrder, OrderRequest, Position


class FaultInjectingBroker:
    """Wraps a broker and raises ``BrokerUnavailable``.

    ``fail_before[method] = n``: the next n calls fail before they reach the inner broker.
    ``lost_response[method] = n``: the next n calls reach the inner broker, then fail.
    """

    def __init__(self, inner: Broker, *, fail_before: Mapping[str, int] | None = None,
                 lost_response: Mapping[str, int] | None = None) -> None:
        self.inner = inner
        self.kind = inner.kind
        self.fail_before = dict(fail_before or {})
        self.lost_response = dict(lost_response or {})
        self.calls: list[str] = []

    def _call(self, name: str, fn: Callable[[], Any]) -> Any:
        self.calls.append(name)
        if self.fail_before.get(name, 0) > 0:
            self.fail_before[name] -= 1
            raise BrokerUnavailable(f"injected failure before {name}")
        result = fn()
        if self.lost_response.get(name, 0) > 0:
            self.lost_response[name] -= 1
            raise BrokerUnavailable(f"injected lost response after {name}")
        return result

    def get_clock(self) -> BrokerClock:
        return self._call("get_clock", self.inner.get_clock)

    def get_account(self) -> AccountSnapshot:
        return self._call("get_account", self.inner.get_account)

    def get_positions(self) -> Mapping[str, Position]:
        return self._call("get_positions", self.inner.get_positions)

    def list_orders(self, *, since: datetime, open_only: bool = False) -> Sequence[BrokerOrder]:
        return self._call("list_orders", lambda: self.inner.list_orders(since=since, open_only=open_only))

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        return self._call("get_order_by_client_id",
                          lambda: self.inner.get_order_by_client_id(client_order_id))

    def submit_order(self, request: OrderRequest) -> BrokerOrder:
        return self._call("submit_order", lambda: self.inner.submit_order(request))


class HookBroker:
    """Passes every call through. Runs ``after_submit(n, order)`` after the n-th accepted
    submission, and can reject the submission for given symbols."""

    def __init__(self, inner: Broker, *, after_submit: Callable[[int, BrokerOrder], None] | None = None,
                 reject_symbols: Sequence[str] = ()) -> None:
        self.inner = inner
        self.kind = inner.kind
        self.after_submit = after_submit
        self.reject_symbols = set(reject_symbols)
        self.submitted = 0

    def get_clock(self) -> BrokerClock:
        return self.inner.get_clock()

    def get_account(self) -> AccountSnapshot:
        return self.inner.get_account()

    def get_positions(self) -> Mapping[str, Position]:
        return self.inner.get_positions()

    def list_orders(self, *, since: datetime, open_only: bool = False) -> Sequence[BrokerOrder]:
        return self.inner.list_orders(since=since, open_only=open_only)

    def get_order_by_client_id(self, client_order_id: str) -> BrokerOrder | None:
        return self.inner.get_order_by_client_id(client_order_id)

    def submit_order(self, request: OrderRequest) -> BrokerOrder:
        if request.symbol in self.reject_symbols:
            raise BrokerRejected(f"test rejects {request.symbol}")
        order = self.inner.submit_order(request)
        self.submitted += 1
        if self.after_submit is not None:
            self.after_submit(self.submitted, order)
        return order


class FailAfterFirstSubmit(FaultInjectingBroker):
    """The first submit_order succeeds; every later one fails with BrokerUnavailable."""

    def __init__(self, inner, fail_reconcile_listing=False):
        super().__init__(inner)
        self.submits = 0
        self.fail_reconcile_listing = fail_reconcile_listing

    def submit_order(self, request):
        self.submits += 1
        if self.submits > 1:
            raise BrokerUnavailable("injected")
        return self.inner.submit_order(request)

    def list_orders(self, *, since, open_only=False):
        if self.fail_reconcile_listing and not open_only:
            raise BrokerUnavailable("injected listing failure")
        return self.inner.list_orders(since=since, open_only=open_only)
