"""Compute item_metrics for one house from the stored prices, using the pure functions in metrics.

Which data feeds which measure:
- "now" values (minp, mkt, qty, n): the latest live scan (prices_hourly).
- ma_24h and the turnover estimate: hourly scans of the last 24 h / 7 d.
- typical_price, ma_7d, cv_14d, chg_7d: daily rows (our rollups + Umbral backfill), which are
  complete even when the Mac slept, so they do not depend on how many hourly scans we have.
"""

from __future__ import annotations

import sqlite3
import time
from collections import defaultdict
from dataclasses import dataclass

from . import metrics as m
from .config import AnalysisSettings

DAY = m.DAY


@dataclass
class _ItemData:
    hourly: list[tuple[int, float]]  # (ts, mkt)
    qty: list[tuple[int, float]]  # (ts, qty)
    daily: list[tuple[int, float]]  # (day, mkt)


def _load(conn: sqlite3.Connection, house: int, now: int) -> dict[int, _ItemData]:
    data: dict[int, _ItemData] = defaultdict(lambda: _ItemData([], [], []))
    for r in conn.execute(
        "SELECT item_id, ts, mkt, qty FROM prices_hourly WHERE house_id=? AND ts>? ORDER BY ts",
        (house, now - 7 * DAY),
    ):
        data[r[0]].hourly.append((r[1], r[2]))
        data[r[0]].qty.append((r[1], r[3]))
    for r in conn.execute(
        "SELECT item_id, day, mkt FROM prices_daily WHERE house_id=? AND day>? ORDER BY day",
        (house, now - 15 * DAY),
    ):
        data[r[0]].daily.append((r[1], r[2]))
    return data


def _latest_scan(conn: sqlite3.Connection, house: int) -> int | None:
    return conn.execute("SELECT MAX(ts) FROM prices_hourly WHERE house_id=?", (house,)).fetchone()[0]


def _value_at(series: list[tuple[int, float]], ts: int, tolerance: int) -> float | None:
    """The value of the point closest to ts, if one lies within tolerance seconds."""
    best = min(series, key=lambda p: abs(p[0] - ts), default=None)
    if best is None or abs(best[0] - ts) > tolerance:
        return None
    return best[1]


def item_measures(
    now_row: sqlite3.Row, d: _ItemData, tsm: sqlite3.Row | None, scan_ts: int, s: AnalysisSettings
) -> dict:
    """All measures of one item. Pure apart from reading the rows handed in."""
    today = scan_ts - scan_ts % DAY
    past_days = [(day, v) for day, v in d.daily if day < today]  # today's row is still filling
    typical = m.median(v for day, v in past_days if day >= today - 7 * DAY)
    turnover = m.turnover_estimate(
        d.qty, noise_share=s.turnover_noise_share,
        max_gap_hours=s.turnover_max_gap_hours, min_hours=s.turnover_min_hours,
    )
    tsm_spd = tsm["sold_per_day"] if tsm else None
    sold_per_day, sold_source = m.choose_sold_per_day(
        tsm_spd, turnover.per_day, turnover.hours_covered, s.own_estimate_min_hours)
    minp = now_row["minp"]
    return {
        "minp": minp, "mkt": now_row["mkt"], "med": now_row["med"], "qty": now_row["qty"], "n": now_row["n"],
        "ma_24h": m.moving_average(d.hourly, scan_ts, DAY),
        "ma_7d": m.mean(v for day, v in past_days if day >= today - 7 * DAY),
        "typical_price": typical,
        "discount": (1 - minp / typical) if typical and minp else None,
        "discount_mkt": (1 - now_row["mkt"] / typical) if typical and now_row["mkt"] else None,
        "cv_14d": m.coefficient_of_variation([v for _, v in past_days]),
        "chg_24h": m.pct_change(_value_at(d.hourly, scan_ts - DAY, 2 * 3600), now_row["mkt"]),
        "chg_7d": m.pct_change(_value_at(d.daily, today - 7 * DAY, 0), now_row["mkt"]),
        "trend": m.trend(d.daily, today),
        "est_sold_per_day": turnover.per_day,
        "est_hours": turnover.hours_covered,
        "tsm_sold_per_day": tsm_spd,
        "sale_rate": tsm["sale_rate"] if tsm else None,
        "sold_per_day": sold_per_day,
        "sold_source": sold_source,
        "liquidity": m.liquidity_factor(sold_per_day, now_row["qty"], s.liquidity_full_at),
    }


COLUMNS = (
    "minp", "mkt", "med", "qty", "n", "ma_24h", "ma_7d", "typical_price", "discount", "discount_mkt", "cv_14d",
    "chg_24h", "chg_7d", "trend", "est_sold_per_day", "est_hours", "tsm_sold_per_day", "sale_rate",
    "sold_per_day", "sold_source", "liquidity",
)


def compute_house(conn: sqlite3.Connection, house: int, settings: AnalysisSettings, now: int | None = None) -> int:
    """Recompute item_metrics for every item in the house's latest scan. Returns rows written."""
    now = now or int(time.time())
    scan_ts = _latest_scan(conn, house)
    if scan_ts is None:
        return 0
    data = _load(conn, house, scan_ts)
    tsm = {r["item_id"]: r for r in conn.execute("SELECT * FROM tsm_stats")}
    current = conn.execute("SELECT * FROM prices_hourly WHERE house_id=? AND ts=?", (house, scan_ts)).fetchall()
    rows = []
    for r in current:
        measures = item_measures(r, data[r["item_id"]], tsm.get(r["item_id"]), scan_ts, settings)
        rows.append((house, r["item_id"], now, scan_ts, *(measures[c] for c in COLUMNS)))
    placeholders = ",".join("?" * (4 + len(COLUMNS)))
    with conn:
        conn.execute("DELETE FROM item_metrics WHERE house_id=?", (house,))
        conn.executemany(f"INSERT INTO item_metrics VALUES ({placeholders})", rows)
    return len(rows)
