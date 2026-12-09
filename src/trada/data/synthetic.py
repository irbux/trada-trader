"""Synthetic data from a seeded fixture file (design C.2, A.11).

Data is synthetic only when the package builds it from a fixture with a seed.
A file in a cache or snapshot folder is real data, whatever its manifest says.
The builder uses a seeded PRNG; the engine itself has no random value.
"""

from __future__ import annotations

import json
import random
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from pathlib import Path
from typing import Any

from trada.data.bars import Bar, History, regular_bar
from trada.data.calendar import ExchangeCalendar
from trada.data.events import Dividend, Split, Termination

SYNTHETIC_SCHEMA = "trada/synthetic/1"
CENT = Decimal("0.01")


class SyntheticError(ValueError):
    """The synthetic fixture is not valid."""


def _dec(value: Any, where: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (str, int, Decimal)):
        raise SyntheticError(f"{where}: must be a decimal string or integer")
    result = Decimal(str(value))
    if not result.is_finite():
        raise SyntheticError(f"{where}: must be finite")
    return result


def load_fixture(path: str | Path) -> dict[str, Any]:
    doc = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(doc, dict) or doc.get("schema") != SYNTHETIC_SCHEMA:
        raise SyntheticError(f"the fixture must have schema {SYNTHETIC_SCHEMA!r}")
    if not isinstance(doc.get("seed"), int):
        raise SyntheticError("fixture.seed must be an integer")
    if not isinstance(doc.get("symbols"), list) or not doc["symbols"]:
        raise SyntheticError("fixture.symbols must be a non-empty list")
    return doc


def _round_cent(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _walk(rng: random.Random, sessions: tuple[date, ...], base: Decimal,
          drift: Decimal, vol: Decimal) -> tuple[Bar, ...]:
    bars: list[Bar] = []
    prev_close = base
    for day in sessions:
        shock = Decimal(str(rng.gauss(0.0, 1.0)))
        ret = drift + vol * shock
        close = _round_cent(max(prev_close * (Decimal(1) + ret), CENT))
        open_ = _round_cent(max(prev_close * (Decimal(1) + drift / 2), CENT))
        high = _round_cent(max(open_, close) * Decimal("1.002"))
        low = _round_cent(min(open_, close) * Decimal("0.998"))
        volume = Decimal(rng.randint(1_000_000, 5_000_000))
        bars.append(regular_bar(day, open_, high, low, close, volume, close))
        prev_close = close
    return tuple(bars)


def _explicit_bars(symbol: str, items: list[dict[str, Any]]) -> tuple[Bar, ...]:
    bars: list[Bar] = []
    for item in items:
        day = date.fromisoformat(item["date"])
        bar_class = item.get("bar_class", "regular")
        def opt(name: str) -> Decimal | None:
            return None if item.get(name) in (None, "") else _dec(item[name], f"{symbol}.{name}")
        bars.append(Bar(day, bar_class, opt("open"), opt("high"), opt("low"),
                        opt("close"), opt("volume"), opt("vendor_adj_close")))
    return tuple(bars)


def build_synthetic_history(fixture: dict[str, Any], calendar: ExchangeCalendar, *,
                            start: date, end: date, allow_explicit: bool = False) -> History:
    """Build a History over the calendar sessions from ``start`` to ``end``.

    The public synthetic route generates every bar from the seed (A.11, R16). A
    handcrafted price history (``bars``) is refused unless ``allow_explicit`` is
    set, which only isolated unit tests do; arbitrary external histories cannot
    enter the synthetic route without the real-data guard.
    """
    sessions = calendar.sessions_between(start, end)
    if not sessions:
        raise SyntheticError("the synthetic range has no session")
    explicit = fixture.get("bars", {})
    if explicit and not allow_explicit:
        raise SyntheticError("the public synthetic route accepts only seed-generated bars, "
                             "not a handcrafted price history")
    seed = fixture["seed"]
    base = _dec(fixture.get("base_price", "100"), "base_price")
    drift = _dec(fixture.get("drift_bps", "2"), "drift_bps") / Decimal(10000)
    vol = _dec(fixture.get("vol_bps", "50"), "vol_bps") / Decimal(10000)
    bars: dict[str, tuple[Bar, ...]] = {}
    for offset, symbol in enumerate(fixture["symbols"]):
        if symbol in explicit:
            bars[symbol] = _explicit_bars(symbol, explicit[symbol])
        else:
            rng = random.Random(seed + offset)
            symbol_base = _dec(fixture.get("base_prices", {}).get(symbol, base), f"base_prices.{symbol}")
            bars[symbol] = _walk(rng, sessions, symbol_base, drift, vol)
    dividends: dict[str, tuple[Dividend, ...]] = {}
    splits: dict[str, tuple[Split, ...]] = {}
    terminations: dict[str, Termination] = {}
    for event in fixture.get("events", []):
        symbol = event["symbol"]
        kind = event["kind"]
        announced = date.fromisoformat(event["announced_on"]) if event.get("announced_on") else None
        evidence = event.get("announcement_evidence_kind")
        if kind == "dividend":
            dividends.setdefault(symbol, []).append(Dividend(
                symbol, date.fromisoformat(event["ex_date"]), _dec(event["amount"], "amount"),
                date.fromisoformat(event["pay_date"]) if event.get("pay_date") else None,
                date.fromisoformat(event["record_date"]) if event.get("record_date") else None,
                announced, evidence))
        elif kind == "split":
            splits.setdefault(symbol, []).append(Split(
                symbol, date.fromisoformat(event["ex_date"]), _dec(event["new"], "new"),
                _dec(event["old"], "old"), announced, evidence))
        elif kind == "termination":
            terminations[symbol] = Termination(
                symbol, date.fromisoformat(event["date"]),
                _dec(event["proceeds"], "proceeds") if event.get("proceeds") else None)
        else:
            raise SyntheticError(f"unknown event kind {kind!r}")
    return History(calendar=calendar, start=start, bars=bars,
                   dividends={s: tuple(v) for s, v in dividends.items()},
                   splits={s: tuple(v) for s, v in splits.items()}, terminations=terminations)