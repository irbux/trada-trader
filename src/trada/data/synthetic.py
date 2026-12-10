"""Synthetic data from a seeded fixture file (design C.2, A.11).

Data is synthetic only when the package builds it from a fixture with a seed.
A file in a cache or snapshot folder is real data, whatever its manifest says.
The builder uses a seeded PRNG; the engine itself has no random value.
"""

from __future__ import annotations

import json
import random
from datetime import date, time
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


def _time(value: Any, where: str) -> time | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise SyntheticError(f"{where}: must be an HH:MM[:SS] string")
    try:
        return time.fromisoformat(value)
    except ValueError as exc:
        raise SyntheticError(f"{where}: invalid time {value!r}") from exc


def _date_opt(value: Any) -> date | None:
    return date.fromisoformat(value) if value else None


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
    enter the synthetic route without the real-data guard (deferred to PR B). A
    documented termination ends the generated bars of its fund on the termination
    day; the code never creates later bars for a closed fund (A.2, Q-C).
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
    dividends: dict[str, tuple[Dividend, ...]] = {}
    splits: dict[str, tuple[Split, ...]] = {}
    terminations: dict[str, Termination] = {}
    for event in fixture.get("events", []):
        symbol = event["symbol"]
        kind = event["kind"]
        announced = _date_opt(event.get("announced_on"))
        evidence = event.get("announcement_evidence_kind")
        announced_at = _time(event.get("announcement_time"), "announcement_time")
        if kind == "dividend":
            dividends.setdefault(symbol, []).append(Dividend(
                symbol, date.fromisoformat(event["ex_date"]), _dec(event["amount"], "amount"),
                _date_opt(event.get("pay_date")), _date_opt(event.get("record_date")),
                announced, evidence, announced_at))
        elif kind == "split":
            splits.setdefault(symbol, []).append(Split(
                symbol, date.fromisoformat(event["ex_date"]), _dec(event["new"], "new"),
                _dec(event["old"], "old"), announced, evidence, announced_at,
                cash_in_lieu=event.get("cash_in_lieu", False),
                cash_in_lieu_pay_date=_date_opt(event.get("cash_in_lieu_pay_date")),
                cash_in_lieu_amount=(_dec(event["cash_in_lieu_amount"], "cash_in_lieu_amount")
                                     if event.get("cash_in_lieu_amount") else None),
                cash_in_lieu_announced_on=_date_opt(event.get("cash_in_lieu_announced_on")),
                cash_in_lieu_evidence_kind=event.get("cash_in_lieu_evidence_kind"),
                cash_in_lieu_announced_at=_time(event.get("cash_in_lieu_announcement_time"),
                                                "cash_in_lieu_announcement_time")))
        elif kind == "termination":
            # A numeric 0 is a known zero rate. Only null or an absent value is
            # unresolved consideration (S1, Q-C).
            proceeds = event.get("proceeds")
            terminations[symbol] = Termination(
                symbol, date.fromisoformat(event["date"]),
                None if proceeds is None else _dec(proceeds, "proceeds"))
        else:
            raise SyntheticError(f"unknown event kind {kind!r}")
    bars: dict[str, tuple[Bar, ...]] = {}
    for offset, symbol in enumerate(fixture["symbols"]):
        if symbol in explicit:
            bars[symbol] = _explicit_bars(symbol, explicit[symbol])
        else:
            rng = random.Random(seed + offset)
            symbol_base = _dec(fixture.get("base_prices", {}).get(symbol, base), f"base_prices.{symbol}")
            term = terminations.get(symbol)
            sym_sessions = sessions if term is None else tuple(d for d in sessions if d <= term.day)
            bars[symbol] = _walk(rng, sym_sessions, symbol_base, drift, vol)
    return History(calendar=calendar, start=start, bars=bars,
                   dividends={s: tuple(v) for s, v in dividends.items()},
                   splits={s: tuple(v) for s, v in splits.items()}, terminations=terminations)