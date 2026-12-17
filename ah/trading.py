"""Flip candidates: items listed clearly under their typical price, ranked by expected gain.

For one item in one house:
- buy price  = mkt now (the average of the cheapest 15 % of units: what you can actually buy a
  handful of, not the single cheapest unit);
- sell price = typical price minus a small undercut;
- p_sell     = TSM's sale rate (share of auctions that sell), else a configured default;
- profit/unit = profit_after_cut(buy, sell, house cut, deposit, p_sell);
- units      = how many you can expect to resell in `hold_days`: the smaller of the cheap units
  on offer and sales per day x hold days;
- score      = profit/unit x units x liquidity. Ranks a sure 5 g over an unlikely 50 g.

Cross-house: buy in one house at its mkt, sell in the other at that house's typical price and cut.
"""

from __future__ import annotations

import sqlite3
from dataclasses import asdict, dataclass

from . import metrics as m
from .config import HouseRules, TradingSettings


@dataclass
class Candidate:
    item_id: int
    name: str
    quality: int | None
    buy_house: int
    sell_house: int
    buy_price: float
    sell_price: float
    typical_price: float
    discount: float
    profit_unit: float
    margin: float
    units: float
    expected_gain: float
    score: float
    sold_per_day: float | None
    liquidity: float
    cv_14d: float | None
    trend: float | None
    qty: int | None

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass(frozen=True)
class Side:
    """The numbers of one item in one house that a trade needs."""

    house: int
    mkt: float | None
    typical: float | None
    qty: float | None
    sold_per_day: float | None
    sale_rate: float | None
    liquidity: float
    cv: float | None
    trend: float | None = None


def evaluate(buy: Side, sell: Side, rules: HouseRules, s: TradingSettings) -> dict | None:
    """Score buying on `buy` and relisting on `sell` (the same house for a plain flip).

    Returns the numbers, or None when the trade fails a threshold.
    """
    if not (buy.mkt and sell.typical) or sell.typical < s.min_typical_gold * 10_000:
        return None
    if not _stable(sell, s):
        return None
    discount = 1 - buy.mkt / sell.typical
    if discount < s.min_discount or sell.liquidity < s.min_liquidity:
        return None
    sell_price = sell.typical * (1 - s.sell_undercut)
    p_sell = sell.sale_rate if sell.sale_rate is not None else s.default_sell_probability
    deposit = m.deposit_estimate(sell_price, rules.deposit_pct)
    profit = m.profit_after_cut(buy.mkt, sell_price, rules.ah_cut, deposit, min(1.0, max(0.0, p_sell)))
    if profit < s.min_profit_gold * 10_000:
        return None
    units = _units(buy, sell, s)
    return {
        "buy_price": buy.mkt, "sell_price": sell_price, "typical_price": sell.typical,
        "discount": discount, "profit_unit": profit, "margin": profit / buy.mkt, "units": units,
        "expected_gain": profit * units, "score": profit * units * sell.liquidity,
    }


def _stable(sell: Side, s: TradingSettings) -> bool:
    """The typical price is a fair anchor: not swinging wildly and not in a falling market."""
    if sell.cv is not None and sell.cv > s.max_cv:
        return False
    return sell.trend is None or sell.trend >= s.min_trend


def _units(buy: Side, sell: Side, s: TradingSettings) -> float:
    on_offer = max(1.0, (buy.qty or 0) * s.buyable_share)
    resellable = (sell.sold_per_day or 0) * s.hold_days
    return max(1.0, min(on_offer, resellable)) if resellable else 1.0


# --- reading from the database ------------------------------------------------------------

_QUERY = """
SELECT m.*, i.name, i.quality,
       COALESCE(m.tsm_sold_per_day, m.est_sold_per_day) AS sold_per_day
FROM item_metrics m JOIN items i USING (item_id)
WHERE m.house_id = ?
"""


def _side(r: sqlite3.Row) -> Side:
    return Side(r["house_id"], r["mkt"], r["typical_price"], r["qty"], r["sold_per_day"],
                r["sale_rate"], r["liquidity"] or 0.0, r["cv_14d"], r["trend"])


def _candidate(buy_row: sqlite3.Row, sell_row: sqlite3.Row, numbers: dict) -> Candidate:
    return Candidate(
        item_id=buy_row["item_id"], name=buy_row["name"], quality=buy_row["quality"],
        buy_house=buy_row["house_id"], sell_house=sell_row["house_id"],
        sold_per_day=sell_row["sold_per_day"], liquidity=sell_row["liquidity"] or 0.0,
        cv_14d=sell_row["cv_14d"], trend=sell_row["trend"], qty=buy_row["qty"], **numbers,
    )


def flips(conn: sqlite3.Connection, house: int, rules: HouseRules, s: TradingSettings) -> list[Candidate]:
    out = []
    for r in conn.execute(_QUERY, (house,)):
        side = _side(r)
        numbers = evaluate(side, side, rules, s)
        if numbers:
            out.append(_candidate(r, r, numbers))
    return sorted(out, key=lambda c: c.score, reverse=True)


def cross_house(
    conn: sqlite3.Connection, buy_house: int, sell_house: int, sell_rules: HouseRules, s: TradingSettings
) -> list[Candidate]:
    sell_rows = {r["item_id"]: r for r in conn.execute(_QUERY, (sell_house,))}
    out = []
    for r in conn.execute(_QUERY, (buy_house,)):
        target = sell_rows.get(r["item_id"])
        if target is None:
            continue
        numbers = evaluate(_side(r), _side(target), sell_rules, s)
        if numbers:
            out.append(_candidate(r, target, numbers))
    return sorted(out, key=lambda c: c.score, reverse=True)
