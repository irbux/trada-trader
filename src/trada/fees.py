"""Cost and fee model (design A.4).

Price cost is 10 bps per side (half-spread 5 + slippage 5). The stress run doubles
it. Fees come from the dated broker schedule: SEC on sells, TAF on sells (rate 0),
CAT on both sides. Each fee type is summed for the day on the exact executed
quantities and values, rounded up to the next cent one time, then multiplied by
the cost multiplier for the stress run.
"""

from __future__ import annotations

from decimal import Decimal, ROUND_CEILING
from typing import Sequence

from trada.prereg import Fees

ZERO = Decimal(0)
CENT = Decimal("0.01")


def ceil_cent(value: Decimal) -> Decimal:
    return value.quantize(CENT, rounding=ROUND_CEILING)


def fill_price(open_price: Decimal, side: str, cost_per_side: Decimal) -> Decimal:
    if side == "buy":
        return open_price * (Decimal(1) + cost_per_side)
    return open_price * (Decimal(1) - cost_per_side)


def compute_day_fees(buys: Sequence[tuple[Decimal, Decimal]],
                     sells: Sequence[tuple[Decimal, Decimal]],
                     fees: Fees, multiplier: Decimal) -> dict[str, Decimal]:
    """Each entry is (quantity, value). Round each fee type up to the cent, then
    multiply by the cost multiplier (the stress rule)."""
    sell_value = sum((value for _, value in sells), ZERO)
    sell_qty = sum((qty for qty, _ in sells), ZERO)
    all_qty = sell_qty + sum((qty for qty, _ in buys), ZERO)
    sec = ceil_cent(sell_value * fees.sec_sell_rate) * multiplier
    taf = ceil_cent(sell_qty * fees.taf_per_share_sell) * multiplier
    cat = ceil_cent(all_qty * fees.cat_per_share) * multiplier
    return {"sec": sec, "taf": taf, "cat": cat, "total": sec + taf + cat}


def buy_fees(buys: Sequence[tuple[Decimal, Decimal]], fees: Fees, multiplier: Decimal) -> Decimal:
    """The fees of the buys only: CAT on the buy shares (SEC and TAF are sells only)."""
    buy_qty = sum((qty for qty, _ in buys), ZERO)
    return ceil_cent(buy_qty * fees.cat_per_share) * multiplier