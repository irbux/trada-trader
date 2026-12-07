"""Transport interface and the fake transport."""

from __future__ import annotations

import pytest

from trada.broker.transport import (
    FakeTransport,
    TransportRequest,
    TransportResponse,
    TransportTimeout,
    UnexpectedRequest,
)


def test_scripted_response_and_record():
    fake = FakeTransport()
    fake.script("GET", "/v2/clock", TransportResponse(200, {"is_open": True}))
    request = TransportRequest("GET", "/v2/clock")
    assert fake.send(request) == TransportResponse(200, {"is_open": True})
    assert fake.requests == [request]
    assert fake.pending() == 0


def test_scripted_error_is_raised():
    fake = FakeTransport().script("POST", "/v2/orders", TransportTimeout("slow"))
    with pytest.raises(TransportTimeout):
        fake.send(TransportRequest("POST", "/v2/orders", json={"qty": "1"}))
    assert len(fake.requests) == 1


def test_items_are_used_in_order_once():
    fake = FakeTransport()
    fake.script("GET", "/a", TransportResponse(500)).script("GET", "/a", TransportResponse(200))
    assert fake.send(TransportRequest("GET", "/a")).status == 500
    assert fake.send(TransportRequest("GET", "/a")).status == 200
    with pytest.raises(UnexpectedRequest):
        fake.send(TransportRequest("GET", "/a"))


def test_unscripted_request_raises():
    with pytest.raises(UnexpectedRequest):
        FakeTransport().send(TransportRequest("GET", "/nothing"))


@pytest.mark.parametrize("path", ["v2/orders", "//host/v2", "/host:443/v2", ""])
def test_request_has_a_path_only(path):
    with pytest.raises(ValueError):
        TransportRequest("GET", path)


def test_method_must_be_upper_case():
    with pytest.raises(ValueError):
        TransportRequest("get", "/a")
