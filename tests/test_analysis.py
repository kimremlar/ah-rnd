from __future__ import annotations

import pytest

from ah import analysis, db
from ah.config import AnalysisSettings
from tests.conftest import item_row

DAY, H = db.DAY, 3600
TODAY = 1_797_465_600  # 2026-12-17 00:00 UTC


def backfill_days(conn, item_id, mkts):
    """Daily history ending yesterday: mkts[-1] is yesterday."""
    days = [TODAY - (len(mkts) - i) * DAY for i in range(len(mkts))]
    hist = {"house": 111, "ts": TODAY, "days": days, "fields": ["minp", "mkt", "med", "qty"],
            "items": {str(item_id): [[v, v, v, 10] for v in mkts]}}
    db.store_backfill(conn, hist, now=TODAY)


def test_discount_is_measured_against_the_median_of_past_days(conn):
    backfill_days(conn, 1, [1000] * 6 + [5000])  # one spike day does not move the median
    db.store_live_snapshot(conn, 111, TODAY + 10 * H, TODAY, [item_row(1, 800)], now=TODAY)
    db.rollup_days(conn, 111, [TODAY])
    analysis.compute_house(conn, 111, AnalysisSettings(), now=TODAY + 10 * H)
    row = conn.execute("SELECT * FROM item_metrics WHERE item_id=1").fetchone()
    assert row["typical_price"] == 1000
    assert row["discount"] == pytest.approx(0.2)
    assert row["minp"] == 800


def test_tsm_sales_drive_liquidity_and_own_estimate_is_kept_beside_it(conn):
    backfill_days(conn, 1, [1000] * 7)
    for hour, qty in enumerate([100, 90, 80, 70, 60, 50, 40, 30]):
        db.store_live_snapshot(conn, 111, TODAY + hour * H, TODAY, [item_row(1, 900, qty, sold_per_day=12)],
                               now=TODAY)
    analysis.compute_house(conn, 111, AnalysisSettings(turnover_noise_share=0), now=TODAY + 8 * H)
    row = conn.execute("SELECT * FROM item_metrics WHERE item_id=1").fetchone()
    assert row["tsm_sold_per_day"] == 12
    assert row["est_sold_per_day"] == pytest.approx(70 / 7 * 24)  # 10 units per hour
    assert row["liquidity"] > 0


def test_items_without_history_get_no_discount(conn):
    db.store_live_snapshot(conn, 111, TODAY + H, TODAY, [item_row(5, 800)], now=TODAY)
    analysis.compute_house(conn, 111, AnalysisSettings(), now=TODAY + H)
    row = conn.execute("SELECT * FROM item_metrics WHERE item_id=5").fetchone()
    assert row["typical_price"] is None and row["discount"] is None


def test_liquidity_switches_to_our_estimate_after_48_hours(conn):
    backfill_days(conn, 1, [1000] * 7)
    # 50 hourly scans, 2 units gone each hour -> 48 units/day; TSM claims 500/day
    for hour in range(50):
        db.store_live_snapshot(conn, 111, TODAY - 49 * H + hour * H, TODAY,
                               [item_row(1, 900, 1000 - 2 * hour, sold_per_day=500)], now=TODAY)
    analysis.compute_house(conn, 111, AnalysisSettings(turnover_noise_share=0), now=TODAY)
    row = conn.execute("SELECT * FROM item_metrics WHERE item_id=1").fetchone()
    assert row["sold_source"] == "egen"
    assert row["sold_per_day"] == pytest.approx(48)
    assert row["tsm_sold_per_day"] == 500
