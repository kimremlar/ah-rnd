"""Craft analysis: what the reagents of a recipe cost against what the product sells for.

For one recipe in one house:
- reagent cost = sum of quantity x unit price, where the unit price is a vendor price from
  vendor_prices.yaml when you set one, else the reagent's market value on the AH now (`mkt`);
- sell price   = the lower of the product's market value now and its typical price (you have
  to match the current listings, and a spike above typical will not last);
- revenue      = sell price x units made x (1 - AH cut), minus the expected deposit loss;
- profit/craft = revenue - reagent cost;
- per day      = profit/craft x crafts the market absorbs a day x your market share, capped at one
  craft per cooldown for recipes with one (crafting.cooldowns in config.yaml).

"Buy or craft": the product's market value per unit against the reagent cost per unit, so you can
see when buying the finished item is cheaper than making it (for your own use, or to resell).
A recipe with a reagent that has neither an AH nor a vendor price is shown as incomplete.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from . import metrics as m
from .config import ROOT, CraftSettings, HouseRules


@dataclass(frozen=True)
class Price:
    """What the app knows about one item in one house."""

    item_id: int
    name: str
    quality: int | None = None
    mkt: float | None = None
    typical: float | None = None
    sold_per_day: float | None = None
    sold_source: str | None = None
    liquidity: float = 0.0
    trend: float | None = None
    sale_rate: float | None = None


@dataclass
class Recipe:
    spell: int
    name: str
    profession: str
    product: int | None
    qty: float
    skill: int | None
    reagents: list[tuple[int, float]] = field(default_factory=list)
    taught_by: bool = False


@dataclass
class ReagentLine:
    item_id: int
    name: str
    qty: float
    unit: float | None
    source: str  # ah | vendor | mangler

    @property
    def total(self) -> float | None:
        return None if self.unit is None else self.unit * self.qty


@dataclass
class CraftResult:
    recipe: Recipe
    product: Price
    lines: list[ReagentLine]
    cost: float | None
    sell_price: float | None
    revenue: float | None
    profit: float | None
    margin: float | None
    crafts_per_day: float | None
    profit_per_day: float | None
    unit_cost: float | None  # reagent cost per product unit
    buy_vs_craft: float | None  # product mkt per unit / unit cost - 1 (> 0: crafting is cheaper)
    cooldown_days: float | None = None

    @property
    def complete(self) -> bool:
        return self.cost is not None


# --- pure calculation -----------------------------------------------------------------------


def reagent_lines(recipe: Recipe, prices: dict[int, Price], vendor: dict[int, float]) -> list[ReagentLine]:
    lines = []
    for item_id, qty in recipe.reagents:
        p = prices.get(item_id)
        name = p.name if p else f"#{item_id}"
        if item_id in vendor and (p is None or p.mkt is None or vendor[item_id] <= p.mkt):
            lines.append(ReagentLine(item_id, name, qty, vendor[item_id], "vendor"))
        elif p is not None and p.mkt is not None:
            lines.append(ReagentLine(item_id, name, qty, p.mkt, "ah"))
        else:
            lines.append(ReagentLine(item_id, name, qty, None, "mangler"))
    return lines


def sell_price(product: Price) -> float | None:
    candidates = [v for v in (product.mkt, product.typical) if v]
    return min(candidates) if candidates else None


def evaluate(
    recipe: Recipe, product: Price, prices: dict[int, Price], vendor: dict[int, float],
    rules: HouseRules, s: CraftSettings,
) -> CraftResult:
    lines = reagent_lines(recipe, prices, vendor)
    cost = None if any(l.unit is None for l in lines) else sum(l.total for l in lines)
    price = sell_price(product)
    revenue = _revenue(price, recipe.qty, product, rules, s)
    profit = revenue - cost if revenue is not None and cost is not None else None
    crafts = product.sold_per_day / recipe.qty if product.sold_per_day and recipe.qty else None
    cooldown = s.cooldown_for(recipe.name)
    yours = _your_crafts_per_day(crafts, cooldown, s.market_share)
    unit_cost = cost / recipe.qty if cost is not None and recipe.qty else None
    return CraftResult(
        recipe=recipe, product=product, lines=lines, cost=cost, sell_price=price, revenue=revenue,
        profit=profit,
        margin=profit / cost if profit is not None and cost else None,
        crafts_per_day=crafts,
        profit_per_day=profit * yours if profit is not None and yours else None,
        cooldown_days=cooldown,
        unit_cost=unit_cost,
        buy_vs_craft=product.mkt / unit_cost - 1 if product.mkt and unit_cost else None,
    )


def _your_crafts_per_day(market_crafts: float | None, cooldown: float | None, share: float) -> float | None:
    """Crafts a day you can sell: your share of the market, capped by the recipe's cooldown."""
    if not market_crafts:
        return None
    yours = market_crafts * share
    return min(yours, 1 / cooldown) if cooldown else yours


def _revenue(price: float | None, qty: float, product: Price, rules: HouseRules, s: CraftSettings) -> float | None:
    if price is None:
        return None
    p_sell = product.sale_rate if product.sale_rate is not None else s.default_sell_probability
    deposit = m.deposit_estimate(price, rules.deposit_pct)
    return qty * m.profit_after_cut(0, price, rules.ah_cut, deposit, min(1.0, max(0.0, p_sell)))


def passes(r: CraftResult, s: CraftSettings, include_incomplete: bool = False) -> bool:
    if not r.complete:
        return include_incomplete
    if r.profit is None or r.profit < s.min_profit_gold * 10_000:
        return False
    return r.product.liquidity >= s.min_liquidity


# --- loading ----------------------------------------------------------------------------------


def load_recipes(conn: sqlite3.Connection, profession: str | None = None) -> list[Recipe]:
    sql = "SELECT * FROM recipes WHERE product IS NOT NULL"
    args: list[Any] = []
    if profession:
        sql += " AND profession=?"
        args.append(profession)
    recipes = {r["spell"]: Recipe(r["spell"], r["name"], r["profession"], r["product"], r["qty"] or 1, r["skill"])
               for r in conn.execute(sql, args)}
    for spell, item, qty in conn.execute("SELECT spell, item_id, qty FROM recipe_reagents"):
        if spell in recipes:
            recipes[spell].reagents.append((item, qty))
    return list(recipes.values())


def load_prices(conn: sqlite3.Connection, house: int) -> dict[int, Price]:
    prices = {r["item_id"]: Price(r["item_id"], r["name"], r["quality"]) for r in conn.execute("SELECT * FROM items")}
    for r in conn.execute(
        "SELECT m.*, i.name, i.quality FROM item_metrics m JOIN items i USING (item_id) WHERE m.house_id=?", (house,)
    ):
        prices[r["item_id"]] = Price(
            r["item_id"], r["name"], r["quality"], r["mkt"], r["typical_price"], r["sold_per_day"],
            r["sold_source"], r["liquidity"] or 0.0, r["trend"], r["sale_rate"],
        )
    return prices


def load_vendor_prices(conn: sqlite3.Connection, path: Path = ROOT / "vendor_prices.yaml") -> tuple[dict[int, float], list[str]]:
    """Vendor prices in copper by item id, and the names that did not match an item."""
    if not path.exists():
        return {}, []
    raw = (yaml.safe_load(path.read_text()) or {}).get("vendor_prices") or {}
    by_name = {r[1].lower(): r[0] for r in conn.execute("SELECT item_id, name FROM items")}
    out, unknown = {}, []
    for key, price in raw.items():
        if price is None:
            continue
        item_id = key if isinstance(key, int) else by_name.get(str(key).lower())
        if item_id is None:
            unknown.append(str(key))
        else:
            out[item_id] = float(price)
    return out, unknown


def professions(conn: sqlite3.Connection) -> list[str]:
    return [r[0] for r in conn.execute(
        "SELECT DISTINCT profession FROM recipes WHERE product IS NOT NULL ORDER BY profession")]


def analyse(
    conn: sqlite3.Connection, house: int, rules: HouseRules, s: CraftSettings,
    profession: str | None = None, include_incomplete: bool = False,
) -> tuple[list[CraftResult], list[str]]:
    prices = load_prices(conn, house)
    vendor, unknown = load_vendor_prices(conn)
    results = []
    for recipe in load_recipes(conn, profession):
        product = prices.get(recipe.product)
        if product is None or product.mkt is None:
            continue  # nothing to sell against in this house
        r = evaluate(recipe, product, prices, vendor, rules, s)
        if passes(r, s, include_incomplete):
            results.append(r)
    results.sort(key=lambda r: (r.profit_per_day is None, -(r.profit_per_day or 0), -(r.profit or 0)))
    return results, unknown
