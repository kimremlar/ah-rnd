"""Pure calculations. No database, no I/O: everything here is tested in tests/test_metrics.py.

Prices are copper per unit. A series is a list of (ts, value) pairs, oldest first, with
unix-second timestamps.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Sequence

HOUR = 3600
DAY = 86_400

Series = Sequence[tuple[int, float]]


# --- basic statistics -----------------------------------------------------------------


def median(values: Iterable[float | None]) -> float | None:
    """Median of the non-missing values; None when there are none."""
    xs = sorted(v for v in values if v is not None)
    if not xs:
        return None
    mid = len(xs) // 2
    return float(xs[mid]) if len(xs) % 2 else (xs[mid - 1] + xs[mid]) / 2


def mean(values: Iterable[float | None]) -> float | None:
    xs = [v for v in values if v is not None]
    return sum(xs) / len(xs) if xs else None


def window(series: Series, now: int, span: int) -> list[float]:
    """Values with now - span < ts <= now."""
    return [v for ts, v in series if now - span < ts <= now and v is not None]


def moving_average(series: Series, now: int, span: int) -> float | None:
    """Simple average of the values inside the trailing window (24 h, 7 d, ...)."""
    return mean(window(series, now, span))


def coefficient_of_variation(values: Sequence[float]) -> float | None:
    """Population standard deviation divided by the mean: 0.10 = prices swing about 10 %.

    Needs at least three points; a mean of zero has no meaningful ratio.
    """
    xs = [v for v in values if v is not None]
    if len(xs) < 3:
        return None
    m = sum(xs) / len(xs)
    if m <= 0:
        return None
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs)) / m


def pct_change(old: float | None, new: float | None) -> float | None:
    if not old or new is None:
        return None
    return (new - old) / old


def trend(daily: Series, today: int, days: int = 7) -> float | None:
    """Price direction as a change per day: -0.05 = falling about 5 % a day.

    A least-squares line through log(price) of the last `days` full days (today is still filling
    and is left out); the slope b becomes exp(b) - 1. A clearly negative trend means the 7-day
    "typical" price lags a falling market, so a discount against it is not a bargain.
    Needs at least 4 days.
    """
    points = [((d - today) / DAY, math.log(v)) for d, v in daily if today - days * DAY <= d < today and v and v > 0]
    if len(points) < 4:
        return None
    n = len(points)
    mx = sum(x for x, _ in points) / n
    my = sum(y for _, y in points) / n
    sxx = sum((x - mx) ** 2 for x, _ in points)
    slope = sum((x - mx) * (y - my) for x, y in points) / sxx
    return math.exp(slope) - 1


# --- turnover estimate ----------------------------------------------------------------


@dataclass(frozen=True)
class TurnoverEstimate:
    units_gone: float  # units that left the AH between scans, after the noise discount
    hours_covered: float  # hours of consecutive scans the estimate is based on
    per_day: float | None  # units_gone scaled to 24 h; None when coverage is too short


def turnover_estimate(
    qty_series: Series,
    *,
    noise_share: float = 0.3,
    max_gap_hours: float = 2.0,
    min_hours: float = 6.0,
) -> TurnoverEstimate:
    """ESTIMATE of units sold, from falls in the listed quantity between consecutive scans.

    The API shows listings, not sales. When the listed quantity falls between two scans, the
    units that left were sold, cancelled or expired; new listings in the same hour hide sales.
    So this is a rough lower-bound-ish signal of demand, not a sales count:
    - only falls are counted (a rise means new listings, which tells nothing about sales);
    - pairs of scans further apart than `max_gap_hours` are skipped, because a fall over a long
      gap mixes many hours of listing and expiry;
    - `noise_share` of the counted falls is assumed to be cancellations and expiries and removed.
    Prefer TSM's sold_per_day where it exists; this is the fallback and a cross-check.
    """
    gone = 0.0
    covered = 0.0
    for (t0, q0), (t1, q1) in zip(qty_series, qty_series[1:]):
        gap = (t1 - t0) / HOUR
        if gap <= 0 or gap > max_gap_hours or q0 is None or q1 is None:
            continue
        covered += gap
        gone += max(0.0, q0 - q1)
    gone *= 1.0 - noise_share
    per_day = gone / covered * 24 if covered >= min_hours else None
    return TurnoverEstimate(units_gone=gone, hours_covered=covered, per_day=per_day)


def choose_sold_per_day(
    tsm: float | None, own: float | None, own_hours: float, min_hours: float = 48.0
) -> tuple[float | None, str | None]:
    """Which sales figure to trust for one item in one house: (value, "egen" | "tsm" | None).

    TSM's sold_per_day is an average per auction house across the region, so it overstates a
    thin house (Blackwater) and understates a busy one. Our own estimate is house-specific but
    noisy until it rests on enough consecutive hourly scans. So: our own estimate once it covers
    `min_hours`, otherwise TSM, otherwise whatever we have.
    """
    if own is not None and own_hours >= min_hours:
        return own, "egen"
    if tsm is not None:
        return tsm, "tsm"
    if own is not None:
        return own, "egen"
    return None, None


# --- money ----------------------------------------------------------------------------


def deposit_estimate(sell_price: float, deposit_pct: float) -> float:
    """Deposit per unit as a share of the selling price.

    The game bases the deposit on the vendor price, which the API does not give, so this is a
    configurable proxy (see config.yaml). The deposit is refunded on a sale and lost on expiry.
    """
    return max(0.0, sell_price * deposit_pct)


def profit_after_cut(
    buy_price: float,
    sell_price: float,
    ah_cut: float,
    deposit: float = 0.0,
    p_sell: float = 1.0,
) -> float:
    """Expected profit per unit of buying at buy_price and relisting at sell_price.

    The AH keeps `ah_cut` of the sale (0.05 faction houses, 0.15 Blackwater in Classic). The
    deposit comes back when the item sells, so only the share of listings that expire loses it:
    expected deposit cost = deposit * (1 - p_sell).
    """
    if not 0.0 <= ah_cut < 1.0:
        raise ValueError(f"ah_cut must be in [0, 1): {ah_cut}")
    if not 0.0 <= p_sell <= 1.0:
        raise ValueError(f"p_sell must be in [0, 1]: {p_sell}")
    return sell_price * (1.0 - ah_cut) - buy_price - deposit * (1.0 - p_sell)


def break_even_sell_price(buy_price: float, ah_cut: float, deposit: float = 0.0, p_sell: float = 1.0) -> float:
    """Lowest relist price that does not lose money."""
    return (buy_price + deposit * (1.0 - p_sell)) / (1.0 - ah_cut)


def liquidity_factor(sold_per_day: float | None, listed_qty: float | None, full_at: float = 20.0) -> float:
    """0..1: how easily a unit can be sold again.

    Grows with daily sales (full at `full_at` units/day, log-scaled so the first sales count most)
    and is damped when the listed stock already covers many days of sales.
    """
    if not sold_per_day or sold_per_day <= 0:
        return 0.0
    base = min(1.0, math.log1p(sold_per_day) / math.log1p(full_at))
    if not listed_qty or listed_qty <= 0:
        return base
    days_of_stock = listed_qty / sold_per_day
    return base / (1.0 + max(0.0, days_of_stock - 3.0) / 7.0)
