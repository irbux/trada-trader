"""Signal source, market data and overlay interfaces, and the trada-0003 sources.

``FileSignalSource`` and ``StaticMarketData`` read one session inputs file.
``NullOverlay`` returns multiplier 1 with the reason ``overlay_off``.
"""

from __future__ import annotations

import json
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from trada.canonical import sha256_tag
from trada.clock import parse_ts
from trada.models import BaseWeights, OverlayResult, Quote, is_valid_symbol

INPUTS_SCHEMA = "trada/session-inputs/1"


class InputsError(ValueError):
    """The session inputs cannot be loaded."""


class SignalSource(Protocol):
    def base_weights(self, session_date: date, now: datetime) -> BaseWeights: ...


class MarketData(Protocol):
    def quotes(self, symbols: Sequence[str]) -> Mapping[str, Quote]: ...


class OverlaySource(Protocol):
    mode: str

    def multipliers(self, session_date: date, symbols: Sequence[str],
                    now: datetime) -> Mapping[str, OverlayResult]: ...


def _decimal(value: Any, where: str) -> Decimal:
    if not isinstance(value, str):
        raise InputsError(f"{where}: must be a decimal string")
    try:
        result = Decimal(value)
    except InvalidOperation as exc:
        raise InputsError(f"{where}: not a decimal: {value!r}") from exc
    if not result.is_finite():
        raise InputsError(f"{where}: must be finite")
    return result


def _ts(value: Any, where: str) -> datetime:
    try:
        return parse_ts(value)
    except (TypeError, ValueError) as exc:
        raise InputsError(f"{where}: bad timestamp: {exc}") from exc


def _no_float(value: str) -> Any:
    raise InputsError("numbers must be decimal strings, not JSON numbers")


class SessionInputsFile:
    """One session inputs file. It is read once, at the first use."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self._loaded: dict[str, Any] | None = None

    def load(self) -> dict[str, Any]:
        if self._loaded is not None:
            return self._loaded
        try:
            raw = self.path.read_bytes()
        except OSError as exc:
            raise InputsError(f"cannot read the inputs file: {exc.strerror or exc}") from exc
        try:
            doc = json.loads(raw.decode("utf-8"), parse_float=_no_float, parse_int=_no_float)
        except InputsError:
            raise
        except ValueError as exc:
            raise InputsError(f"the inputs file is not JSON: {exc}") from exc
        if not isinstance(doc, dict) or doc.get("schema") != INPUTS_SCHEMA:
            raise InputsError(f"the inputs file must have schema {INPUTS_SCHEMA!r}")
        if set(doc) != {"schema", "weights", "prices"}:
            raise InputsError("the inputs file must have the keys schema, weights and prices")
        w = doc["weights"]
        if not isinstance(w, dict) or set(w) != {"as_of", "source", "values"}:
            raise InputsError("weights must have the keys as_of, source and values")
        if not isinstance(w["source"], str) or not w["source"]:
            raise InputsError("weights.source must be a non-empty string")
        if not isinstance(w["values"], dict):
            raise InputsError("weights.values must be an object")
        weights: dict[str, Decimal] = {}
        for symbol, value in w["values"].items():
            if not is_valid_symbol(symbol):
                raise InputsError(f"weights.values: not a valid symbol: {symbol!r}")
            weights[symbol] = _decimal(value, f"weights.values.{symbol}")
        prices: dict[str, Quote] = {}
        if not isinstance(doc["prices"], dict):
            raise InputsError("prices must be an object")
        for symbol, item in doc["prices"].items():
            if not is_valid_symbol(symbol):
                raise InputsError(f"prices: not a valid symbol: {symbol!r}")
            if not isinstance(item, dict) or set(item) != {"price", "as_of"}:
                raise InputsError(f"prices.{symbol} must have the keys price and as_of")
            prices[symbol] = Quote(_decimal(item["price"], f"prices.{symbol}.price"),
                                   _ts(item["as_of"], f"prices.{symbol}.as_of"))
        self._loaded = {
            "weights": weights,
            "weights_as_of": _ts(w["as_of"], "weights.as_of"),
            "source": w["source"],
            "prices": prices,
            "sha256": sha256_tag(raw),
        }
        return self._loaded

    def describe(self) -> list[dict[str, Any]]:
        loaded = self.load()
        return [{"name": f"session_inputs:{self.path.name}", "as_of": loaded["weights_as_of"],
                 "sha256": loaded["sha256"]}]


class FileSignalSource:
    """Base weights from the session inputs file. It gives no strategy identity."""

    def __init__(self, inputs: SessionInputsFile) -> None:
        self.inputs = inputs

    def base_weights(self, session_date: date, now: datetime) -> BaseWeights:
        loaded = self.inputs.load()
        return BaseWeights(dict(loaded["weights"]), loaded["weights_as_of"], loaded["source"], None)

    def describe_inputs(self) -> list[dict[str, Any]]:
        return self.inputs.describe()


class StaticMarketData:
    """Prices from the session inputs file."""

    def __init__(self, inputs: SessionInputsFile) -> None:
        self.inputs = inputs

    def quotes(self, symbols: Sequence[str]) -> Mapping[str, Quote]:
        prices = self.inputs.load()["prices"]
        return {s: prices[s] for s in symbols if s in prices}

    def describe_inputs(self) -> list[dict[str, Any]]:
        return self.inputs.describe()


class NullOverlay:
    """No overlay: multiplier 1 for each symbol."""

    mode = "off"

    def multipliers(self, session_date: date, symbols: Sequence[str],
                    now: datetime) -> Mapping[str, OverlayResult]:
        return {s: OverlayResult(Decimal(1), None, "overlay_off", None) for s in symbols}
