"""Transport interface and a scripted fake transport.

A request has a path only, with no host. The host belongs to the transport
object, so an adapter cannot send a request to a different host. trada-0003
ships no real transport.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from typing import Any, Mapping, Protocol


class TransportError(Exception):
    """The request failed."""


class TransportTimeout(TransportError):
    """The request timed out. The result is unknown."""


class UnexpectedRequest(TransportError):
    """The fake transport has no script for this request."""


@dataclass(frozen=True)
class TransportRequest:
    method: str
    path: str
    query: Mapping[str, Any] | None = None
    json: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.path, str) or not self.path.startswith("/") or self.path.startswith("//"):
            raise ValueError("a transport request has a path only, starting with one '/'")
        if ":" in self.path.split("?", 1)[0].split("/", 2)[1]:
            raise ValueError("a transport request path must not name a host or scheme")
        if self.method.upper() != self.method or not self.method.isalpha():
            raise ValueError("method must be an upper-case word such as GET")


@dataclass(frozen=True)
class TransportResponse:
    status: int
    json: Any = None


class Transport(Protocol):
    def send(self, request: TransportRequest) -> TransportResponse: ...


@dataclass
class FakeTransport:
    """Returns scripted responses or raises scripted errors for a method and path.

    It records every request. A request with no script raises ``UnexpectedRequest``.
    Each scripted item is used once, in the order it was added.
    """

    requests: list[TransportRequest] = field(default_factory=list)
    _scripts: dict[tuple[str, str], deque[TransportResponse | Exception]] = field(default_factory=dict)

    def script(self, method: str, path: str, item: TransportResponse | Exception) -> "FakeTransport":
        self._scripts.setdefault((method, path), deque()).append(item)
        return self

    def send(self, request: TransportRequest) -> TransportResponse:
        self.requests.append(request)
        queue = self._scripts.get((request.method, request.path))
        if not queue:
            raise UnexpectedRequest(f"no script for {request.method} {request.path}")
        item = queue.popleft()
        if isinstance(item, Exception):
            raise item
        return item

    def pending(self) -> int:
        return sum(len(q) for q in self._scripts.values())
