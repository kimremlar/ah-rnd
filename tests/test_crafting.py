from __future__ import annotations

import dataclasses

import pytest

from ah import crafting, db
from ah.config import CraftSettings, HouseRules
from ah.crafting import Price, Recipe

G = 10_000
RULES = HouseRules(ah_cut=0.05, deposit_pct=0.0)
S = CraftSettings(min_profit_gold=0.5, min_liquidity=0.1, market_share=0.1, default_sell_probability=1.0)

BAR = Price(12360, "Arcanite Bar", mkt=25 * G, typical=30 * G, sold_per_day=100, liquidity=1.0, sale_rate=1.0)
THORIUM = Price(12359, "Thorium Bar", mkt=2 * G)
CRYSTAL = Price(12363, "Arcane Crystal", mkt=10 * G)
PRICES = {p.item_id: p for p in (BAR, THORIUM, CRYSTAL)}
TRANSMUTE = Recipe(17187, "Transmute: Arcanite", "alchemy", 12360, 1, 275, [(12359, 1), (12363, 1)])


def test_profit_is_sale_after_cut_minus_reagents():
    r = crafting.evaluate(TRANSMUTE, BAR, PRICES, {}, RULES, S)
    assert r.cost == 12 * G
    assert r.sell_price == 25 * G  # the lower of market now and typical
    assert r.profit == pytest.approx(25 * G * 0.95 - 12 * G)
    assert r.margin == pytest.approx(r.profit / r.cost)


def test_a_spike_above_typical_is_not_counted_on():
    spiking = dataclasses.replace(BAR, mkt=60 * G, typical=30 * G)
    assert crafting.evaluate(TRANSMUTE, spiking, PRICES, {}, RULES, S).sell_price == 30 * G


def test_multiple_units_per_craft_count_in_revenue_and_unit_cost():
    recipe = dataclasses.replace(TRANSMUTE, qty=3)
    r = crafting.evaluate(recipe, BAR, PRICES, {}, RULES, S)
    assert r.revenue == pytest.approx(3 * 25 * G * 0.95)
    assert r.unit_cost == pytest.approx(4 * G)
    assert r.buy_vs_craft == pytest.approx(25 / 4 - 1)


def test_vendor_price_is_used_only_when_cheaper_than_the_ah():
    cheap = crafting.reagent_lines(TRANSMUTE, PRICES, {12359: 1 * G})
    dear = crafting.reagent_lines(TRANSMUTE, PRICES, {12359: 5 * G})
    assert (cheap[0].unit, cheap[0].source) == (1 * G, "vendor")
    assert (dear[0].unit, dear[0].source) == (2 * G, "ah")


def test_a_reagent_without_any_price_makes_the_recipe_incomplete():
    prices = {**PRICES, 12363: Price(12363, "Arcane Crystal")}  # not on the AH
    r = crafting.evaluate(TRANSMUTE, BAR, prices, {}, RULES, S)
    assert not r.complete and r.profit is None
    assert [l.source for l in r.lines] == ["ah", "mangler"]
    assert not crafting.passes(r, S)
    assert crafting.passes(r, S, include_incomplete=True)


def test_profit_per_day_is_your_market_share_capped_by_cooldown():
    free = crafting.evaluate(TRANSMUTE, BAR, PRICES, {}, RULES, S)
    assert free.profit_per_day == pytest.approx(free.profit * 100 * 0.1)  # 10 of 100 crafts a day
    cd = dataclasses.replace(S, cooldowns={"transmute: *": 2})
    capped = crafting.evaluate(TRANSMUTE, BAR, PRICES, {}, RULES, cd)
    assert capped.cooldown_days == 2
    assert capped.profit_per_day == pytest.approx(capped.profit / 2)


def test_cooldown_patterns_first_match_wins():
    s = CraftSettings(cooldowns={"Transmute: Arcanite": 2, "Transmute: *": 1})
    assert s.cooldown_for("Transmute: Arcanite") == 2
    assert s.cooldown_for("transmute: earth to water") == 1
    assert s.cooldown_for("Mooncloth") is None


def test_unprofitable_or_illiquid_recipes_are_filtered():
    loss = crafting.evaluate(TRANSMUTE, dataclasses.replace(BAR, mkt=11 * G), PRICES, {}, RULES, S)
    assert loss.profit < 0 and not crafting.passes(loss, S)
    illiquid = crafting.evaluate(TRANSMUTE, dataclasses.replace(BAR, liquidity=0.0), PRICES, {}, RULES, S)
    assert not crafting.passes(illiquid, S)


def test_analyse_against_the_database(conn, tmp_path):
    db.replace_recipes(conn, [{"spell": 17187, "recipe": 9840, "name": "Transmute: Arcanite", "profession": "alchemy",
                               "product": 12360, "qty": 1, "reagents": [[12359, 1], [12363, 1]]}])
    for item_id, name, mkt in ((12360, "Arcanite Bar", 25 * G), (12359, "Thorium Bar", 2 * G),
                               (12363, "Arcane Crystal", 10 * G)):
        conn.execute("INSERT INTO items (item_id, name, updated_at) VALUES (?,?,0)", (item_id, name))
        conn.execute("INSERT INTO item_metrics (house_id, item_id, computed_at, ts, mkt, typical_price, "
                     "sold_per_day, sold_source, liquidity, sale_rate) VALUES (111,?,0,0,?,?,100,'tsm',1,1)",
                     (item_id, mkt, mkt))
    vendor = tmp_path / "vendor_prices.yaml"
    vendor.write_text("vendor_prices:\n  thorium bar: 10000\n  Not An Item: 5\n  Empty Line:\n")
    prices, unknown = crafting.load_vendor_prices(conn, vendor)
    assert prices == {12359: 10000.0} and unknown == ["Not An Item"]
    results, _ = crafting.analyse(conn, 111, RULES, S, profession="alchemy")
    assert [r.recipe.name for r in results] == ["Transmute: Arcanite"]
    assert crafting.professions(conn) == ["alchemy"]
