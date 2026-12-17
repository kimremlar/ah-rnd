from __future__ import annotations

import math

import pytest

from ah import metrics as m

H = m.HOUR


# --- median / mean / windows ----------------------------------------------------------


@pytest.mark.parametrize("values, expected", [
    ([5], 5),
    ([3, 1, 2], 2),
    ([4, 1, 3, 2], 2.5),
    ([10, None, 30], 20),
    ([], None),
    ([None, None], None),
])
def test_median(values, expected):
    assert m.median(values) == expected


def test_median_is_robust_to_a_single_outlier():
    assert m.median([100, 101, 99, 100, 1_000_000]) == 100


def test_moving_average_uses_only_the_trailing_window():
    series = [(0, 100.0), (10 * H, 200.0), (20 * H, 300.0), (30 * H, 400.0)]
    assert m.moving_average(series, now=30 * H, span=24 * H) == 300.0  # window 6 h..30 h: the 0 h point is out
    assert m.moving_average(series, now=30 * H, span=15 * H) == 350.0  # window 15 h..30 h
    assert m.moving_average(series, now=30 * H, span=31 * H) == 250.0
    assert m.moving_average([], now=0, span=H) is None


def test_window_excludes_future_points():
    assert m.window([(0, 1.0), (5, 2.0), (10, 3.0)], now=5, span=10) == [1.0, 2.0]


# --- volatility -----------------------------------------------------------------------


def test_cv_is_zero_for_a_flat_price():
    assert m.coefficient_of_variation([100, 100, 100]) == 0


def test_cv_matches_hand_calculation():
    # mean 100, population std sqrt(((90-100)^2 + 0 + (110-100)^2)/3) = sqrt(200/3)
    assert m.coefficient_of_variation([90, 100, 110]) == pytest.approx(math.sqrt(200 / 3) / 100)


def test_cv_needs_three_points():
    assert m.coefficient_of_variation([1, 2]) is None


def test_pct_change():
    assert m.pct_change(200, 250) == pytest.approx(0.25)
    assert m.pct_change(None, 250) is None
    assert m.pct_change(0, 250) is None


# --- turnover estimate ----------------------------------------------------------------


def hourly(qtys, start=0, step=H):
    return [(start + i * step, q) for i, q in enumerate(qtys)]


def test_turnover_counts_only_falls_and_discounts_noise():
    # falls: 100->90 (10), 95->80 (15); the rise 90->95 is new listings and is ignored
    est = m.turnover_estimate(hourly([100, 90, 95, 80, 80, 80, 80]), noise_share=0.2, min_hours=6)
    assert est.units_gone == pytest.approx(25 * 0.8)
    assert est.hours_covered == 6
    assert est.per_day == pytest.approx(20 / 6 * 24)


def test_turnover_skips_long_gaps():
    series = [(0, 100), (H, 90), (10 * H, 10)]  # 9 h gap: the fall of 80 is not counted
    est = m.turnover_estimate(series, noise_share=0, max_gap_hours=2, min_hours=1)
    assert est.units_gone == 10
    assert est.hours_covered == 1


def test_turnover_needs_enough_coverage_for_a_daily_rate():
    est = m.turnover_estimate(hourly([100, 90, 80]), noise_share=0, min_hours=6)
    assert est.units_gone == 20
    assert est.per_day is None


def test_turnover_of_a_stable_listing_is_zero():
    est = m.turnover_estimate(hourly([50] * 10), noise_share=0.3)
    assert est.units_gone == 0 and est.per_day == 0


# --- money ----------------------------------------------------------------------------


def test_profit_after_5_percent_cut():
    # buy 80g, sell 100g on a faction house: 100 * 0.95 - 80 = 15g
    assert m.profit_after_cut(800_000, 1_000_000, 0.05) == pytest.approx(150_000)


def test_profit_after_15_percent_blackwater_cut():
    assert m.profit_after_cut(800_000, 1_000_000, 0.15) == pytest.approx(50_000)


def test_deposit_is_only_lost_on_listings_that_expire():
    # deposit 10g, 70 % chance to sell: expected loss 3g
    assert m.profit_after_cut(80, 100, 0.05, deposit=10, p_sell=0.7) == pytest.approx(95 - 80 - 3)
    assert m.profit_after_cut(80, 100, 0.05, deposit=10, p_sell=1.0) == pytest.approx(15)
    assert m.profit_after_cut(80, 100, 0.05, deposit=10, p_sell=0.0) == pytest.approx(5)


def test_profit_can_be_negative():
    assert m.profit_after_cut(100, 100, 0.05) == pytest.approx(-5)


@pytest.mark.parametrize("cut, p_sell", [(-0.1, 1), (1.0, 1), (0.05, 1.5), (0.05, -0.1)])
def test_profit_rejects_impossible_inputs(cut, p_sell):
    with pytest.raises(ValueError):
        m.profit_after_cut(1, 2, cut, p_sell=p_sell)


def test_break_even_price_gives_zero_profit():
    price = m.break_even_sell_price(800_000, 0.15, deposit=20_000, p_sell=0.5)
    assert m.profit_after_cut(800_000, price, 0.15, deposit=20_000, p_sell=0.5) == pytest.approx(0)


def test_deposit_estimate():
    assert m.deposit_estimate(1_000_000, 0.01) == 10_000
    assert m.deposit_estimate(1_000_000, 0) == 0


# --- liquidity ------------------------------------------------------------------------


def test_liquidity_is_zero_without_sales():
    assert m.liquidity_factor(0, 10) == 0
    assert m.liquidity_factor(None, 10) == 0


def test_liquidity_grows_with_sales_and_caps_at_one():
    low, high, huge = (m.liquidity_factor(x, None) for x in (1, 10, 1000))
    assert 0 < low < high < huge == 1


def test_liquidity_is_damped_by_a_large_stock():
    assert m.liquidity_factor(10, 20) > m.liquidity_factor(10, 500)


# --- trend ----------------------------------------------------------------------------


def daily(values, today=10 * m.DAY):
    """values[-1] is yesterday."""
    return [(today - (len(values) - i) * m.DAY, v) for i, v in enumerate(values)]


def test_trend_of_a_steady_fall_per_day():
    # 5 % lower every day
    prices = [100 * 0.95 ** i for i in range(7)]
    assert m.trend(daily(prices), 10 * m.DAY) == pytest.approx(-0.05)


def test_trend_of_a_flat_market_is_zero():
    assert m.trend(daily([50] * 7), 10 * m.DAY) == pytest.approx(0)


def test_trend_ignores_today_and_needs_four_days():
    series = daily([100] * 7) + [(10 * m.DAY, 1)]  # today's row: ignored
    assert m.trend(series, 10 * m.DAY) == pytest.approx(0)
    assert m.trend(daily([100, 90, 80]), 10 * m.DAY) is None


# --- which sales figure ---------------------------------------------------------------


def test_own_estimate_wins_once_it_covers_enough_hours():
    assert m.choose_sold_per_day(100.0, 40.0, own_hours=48, min_hours=48) == (40.0, "egen")


def test_tsm_is_used_while_our_estimate_is_young():
    assert m.choose_sold_per_day(100.0, 40.0, own_hours=10, min_hours=48) == (100.0, "tsm")


def test_a_young_estimate_beats_nothing():
    assert m.choose_sold_per_day(None, 40.0, own_hours=10) == (40.0, "egen")
    assert m.choose_sold_per_day(None, None, own_hours=0) == (None, None)
