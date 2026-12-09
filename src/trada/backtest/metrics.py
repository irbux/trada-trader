"""Pure metric functions after costs (design C.6).

Statistics use float with math.fsum. Reports write 6 decimal places. Comparisons
use the values before rounding, except the selection rule of A.5. A zero variance
gives "undefined", not 0. A missing SHV window gives "not_available".
"""

from __future__ import annotations

import math
import statistics
from typing import Sequence

SESSIONS_PER_YEAR = 252
UNDEFINED = "undefined"
NOT_AVAILABLE = "not_available"


def daily_returns(equities: Sequence[float]) -> list[float]:
    return [equities[i] / equities[i - 1] - 1.0 for i in range(1, len(equities))]


def mean(values: Sequence[float]) -> float:
    return math.fsum(values) / len(values) if values else 0.0


def sample_std(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    # Exactly-constant inputs have zero variance. Detect them before any rounding
    # of the mean creates a spurious deviation (SME 2, A.5 rule 5).
    first = values[0]
    if all(x == first for x in values):
        return 0.0
    scale = max(abs(x) for x in values)
    if scale == 0.0:
        return 0.0
    # Scale by a power of two (exact) so close values do not lose precision and
    # tiny distinct values do not underflow to zero variance (R21/S15). The
    # standard-library stable deviation is scale-invariant under a power of two.
    factor = 2.0 ** math.floor(math.log2(scale))
    scaled = [x / factor for x in values]
    return statistics.stdev(scaled) * factor


def sharpe(returns: Sequence[float]) -> float | str:
    if not returns:
        return UNDEFINED
    deviation = sample_std(returns)
    if deviation == 0.0:
        return UNDEFINED
    return mean(returns) / deviation * math.sqrt(SESSIONS_PER_YEAR)


def excess_sharpe(returns: Sequence[float], shv_returns: Sequence[float]) -> float | str:
    if len(shv_returns) != len(returns):
        return NOT_AVAILABLE
    return sharpe([r - s for r, s in zip(returns, shv_returns)])


def total_return(equities: Sequence[float]) -> float:
    if len(equities) < 2 or equities[0] == 0.0:
        return 0.0
    return equities[-1] / equities[0] - 1.0


def cagr(equities: Sequence[float]) -> float:
    if len(equities) < 2 or equities[0] <= 0.0:
        return 0.0
    periods = len(equities) - 1
    return (equities[-1] / equities[0]) ** (SESSIONS_PER_YEAR / periods) - 1.0


def volatility(returns: Sequence[float]) -> float:
    return sample_std(returns) * math.sqrt(SESSIONS_PER_YEAR)


def max_drawdown(equities: Sequence[float]) -> float:
    peak = equities[0] if equities else 0.0
    worst = 0.0
    for value in equities:
        peak = max(peak, value)
        if peak > 0.0:
            worst = max(worst, (peak - value) / peak)
    return worst


def turnover_per_year(turnovers: Sequence[float]) -> float:
    if not turnovers:
        return 0.0
    return mean(turnovers) * SESSIONS_PER_YEAR


def round6(value: float) -> float:
    return round(value, 6)


def format_metric(value: float | str) -> str:
    if isinstance(value, str):
        return value
    return f"{value:.6f}"