from __future__ import annotations

import dataclasses

import pytest

from ah import analysis, db, trading
from ah.config import AnalysisSettings, HouseRules, TradingSettings
from tests.conftest import item_row

G = 10_000
DAY, H = db.DAY, 3600
TODAY = 1_797_465_600

FACTION = HouseRules(ah_cut=0.05, deposit_pct=0.0)
BLACKWATER = HouseRules(ah_cut=0.15, deposit_pct=0.0)
S = TradingSettings(min_discount=0.15, min_profit_gold=0.5, min_liquidity=0.0, min_typical_gold=1.0,
                    max_cv=1.0, sell_undercut=0.0, hold_days=2, default_sell_probability=0.5)


def side(mkt, typical, *, qty=100, sold=10.0, sale_rate=1.0, liquidity=0.5, cv=0.1, house=111):
    return trading.Side(house, mkt, typical, qty, sold, sale_rate, liquidity, cv)


def test_flip_profit_is_after_cut():
    # buy at 70g, relist at the typical 100g, 5 % cut: 95 - 70 = 25g per unit
    r = trading.evaluate(side(70 * G, 100 * G), side(70 * G, 100 * G), FACTION, S)
    assert r["profit_unit"] == pytest.approx(25 * G)
    assert r["discount"] == pytest.approx(0.30)
    assert r["margin"] == pytest.approx(25 / 70)


def test_the_same_gap_is_worth_less_on_blackwater():
    faction = trading.evaluate(side(70 * G, 100 * G), side(70 * G, 100 * G), FACTION, S)
    neutral = trading.evaluate(side(70 * G, 100 * G), side(70 * G, 100 * G), BLACKWATER, S)
    assert neutral["profit_unit"] == pytest.approx(15 * G)
    assert neutral["profit_unit"] < faction["profit_unit"]


def test_units_are_limited_by_sales_in_the_holding_period():
    # 1000 listed, 15 % buyable = 150, but only 3/day x 2 days can be resold
    r = trading.evaluate(side(70 * G, 100 * G, qty=1000, sold=3), side(70 * G, 100 * G, qty=1000, sold=3), FACTION, S)
    assert r["units"] == 6
    assert r["expected_gain"] == pytest.approx(6 * 25 * G)


def test_units_are_limited_by_what_is_on_offer():
    r = trading.evaluate(side(70 * G, 100 * G, qty=20, sold=50), side(70 * G, 100 * G, qty=20, sold=50), FACTION, S)
    assert r["units"] == pytest.approx(3)  # 15 % of 20


def test_score_prefers_the_liquid_item():
    liquid = trading.evaluate(side(70 * G, 100 * G), side(70 * G, 100 * G, liquidity=0.9), FACTION, S)
    illiquid = trading.evaluate(side(70 * G, 100 * G), side(70 * G, 100 * G, liquidity=0.1), FACTION, S)
    assert liquid["score"] > illiquid["score"]


@pytest.mark.parametrize("change", [
    {"mkt": 90 * G},                 # only 10 % under typical
    {"typical": 0.5 * G, "mkt": 0.1 * G},  # worth too little
    {"cv": 2.0},                     # typical price meaningless
    {"liquidity": 0.0},
])
def test_thresholds_filter_out(change):
    s = dataclasses.replace(S, min_liquidity=0.1)
    base = dict(mkt=70 * G, typical=100 * G)
    buy_args = {k: v for k, v in {**base, **change}.items() if k in ("mkt", "typical")}
    sell_kw = {k: v for k, v in change.items() if k in ("cv", "liquidity")}
    sell_args = {**base, **{k: v for k, v in change.items() if k in ("mkt", "typical")}}
    assert trading.evaluate(side(**buy_args), side(sell_args["mkt"], sell_args["typical"], **sell_kw), FACTION, s) is None


def test_a_discount_that_the_cut_eats_is_not_a_candidate():
    # 16 % under typical on Blackwater: 100*0.85 - 84 = 1g, below a 2g minimum
    s = dataclasses.replace(S, min_profit_gold=2)
    assert trading.evaluate(side(84 * G, 100 * G), side(84 * G, 100 * G), BLACKWATER, s) is None


def test_expiring_listings_cost_the_deposit():
    rules = HouseRules(ah_cut=0.05, deposit_pct=0.10)
    sure = trading.evaluate(side(70 * G, 100 * G), side(70 * G, 100 * G, sale_rate=1.0), rules, S)
    unsure = trading.evaluate(side(70 * G, 100 * G), side(70 * G, 100 * G, sale_rate=0.5), rules, S)
    assert sure["profit_unit"] - unsure["profit_unit"] == pytest.approx(0.5 * 10 * G)


# --- against the database -----------------------------------------------------------------


def seed(conn, house, item_id, typical_g, now_g, sold=10.0):
    days = [TODAY - (7 - i) * DAY for i in range(7)]
    v = typical_g * G
    db.store_backfill(conn, {"house": house, "ts": TODAY, "days": days, "fields": ["minp", "mkt", "med", "qty"],
                             "items": {str(item_id): [[v, v, v, 50]] * 7}}, now=TODAY)
    row = item_row(item_id, now_g * G - 100, qty=200, sold_per_day=sold)
    row["mkt"] = now_g * G
    db.store_live_snapshot(conn, house, TODAY + H, TODAY, [row], now=TODAY)
    analysis.compute_house(conn, house, AnalysisSettings(), now=TODAY + H)


def test_flips_and_cross_house_from_stored_metrics(conn):
    seed(conn, 111, 1, typical_g=100, now_g=70)   # cheap on Alliance
    seed(conn, 117, 1, typical_g=150, now_g=150)  # dear on Blackwater
    seed(conn, 111, 2, typical_g=100, now_g=99)   # no gap
    flips = trading.flips(conn, 111, FACTION, S)
    assert [c.item_id for c in flips] == [1]
    cross = trading.cross_house(conn, 111, 117, BLACKWATER, S)
    assert [c.item_id for c in cross] == [1]
    assert cross[0].profit_unit == pytest.approx(150 * G * 0.85 - 70 * G)
    assert (cross[0].buy_house, cross[0].sell_house) == (111, 117)


def test_a_falling_market_is_not_a_bargain():
    falling = trading.Side(111, 70 * G, 100 * G, 100, 10.0, 1.0, 0.5, 0.1, trend=-0.06)
    assert trading.evaluate(falling, falling, FACTION, S) is None
    steady = dataclasses.replace(falling, trend=-0.01)
    assert trading.evaluate(steady, steady, FACTION, S) is not None
