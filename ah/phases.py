"""Phase calendar, market index, price moves around past phases and candidates for the next one.

The calendar is phases.yaml (edit it by hand). Each entry names a date and the items and item
categories expected to move. Categories map to the game's item class/subclass codes below.

Market index: on each day, the median across liquid items of their log price change since the
day before, chained. It measures how the economy as a whole moves (early in a new game it
deflates), so an item or a category can be judged against it instead of in isolation.
"""

from __future__ import annotations

import math
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from statistics import median
from typing import Any

import yaml

from .config import ROOT

DAY = 86_400

# Classic item class/subclass codes, as the API's cls/sub fields carry them.
CATEGORIES: dict[str, tuple[int, int | None]] = {
    "explosive": (0, 0), "potion": (0, 1), "elixir": (0, 2), "flask": (0, 3), "scroll": (0, 4),
    "food": (0, 5), "item-enhancement": (0, 6), "bandage": (0, 7), "consumable-other": (0, 8),
    "consumable": (0, None),
    "bag": (1, None), "weapon": (2, None), "armor": (4, None), "ammo": (6, None),
    "parts": (7, 1), "cloth": (7, 5), "leather": (7, 6), "metal-stone": (7, 7), "meat": (7, 8),
    "herb": (7, 9), "elemental": (7, 10), "trade-other": (7, 11), "enchanting": (7, 12),
    "trade-goods": (7, None),
    "recipe": (9, None), "reagent": (15, 1), "holiday": (15, 3),
}


@dataclass
class Phase:
    name: str
    start: int  # unix seconds, 00:00 UTC
    end: int | None = None
    kind: str = "phase"  # phase | event | patch
    notes: str = ""
    categories: list[str] = field(default_factory=list)
    item_refs: list[str | int] = field(default_factory=list)
    item_ids: list[int] = field(default_factory=list)  # resolved from item_refs
    unresolved: list[str] = field(default_factory=list)

    @property
    def start_date(self) -> date:
        return datetime.fromtimestamp(self.start, timezone.utc).date()

    @property
    def end_date(self) -> date | None:
        return datetime.fromtimestamp(self.end, timezone.utc).date() if self.end else None

    def is_past(self, now: int) -> bool:
        return self.start <= now


@dataclass
class Calendar:
    phases: list[Phase]
    errors: list[str]
    path: Path


# --- calendar -----------------------------------------------------------------------------


def _to_ts(value: Any) -> int:
    d = value if isinstance(value, date) else date.fromisoformat(str(value))
    return int(datetime(d.year, d.month, d.day, tzinfo=timezone.utc).timestamp())


def _parse_entry(raw: dict[str, Any]) -> Phase:
    unknown = [c for c in raw.get("categories") or [] if c not in CATEGORIES]
    if unknown:
        raise ValueError(f"unknown categories {unknown}; known: {', '.join(CATEGORIES)}")
    return Phase(
        name=str(raw["name"]),
        start=_to_ts(raw["date"]),
        end=_to_ts(raw["end"]) if raw.get("end") else None,
        kind=str(raw.get("kind", "phase")),
        notes=str(raw.get("notes", "")).strip(),
        categories=list(raw.get("categories") or []),
        item_refs=list(raw.get("items") or []),
    )


def load_calendar(path: Path = ROOT / "phases.yaml") -> Calendar:
    """Read the calendar. A bad entry is reported in `errors`, the rest still load."""
    if not path.exists():
        return Calendar([], [f"{path} not found"], path)
    try:
        raw = yaml.safe_load(path.read_text()) or {}
    except yaml.YAMLError as exc:
        return Calendar([], [f"YAML error: {exc}"], path)
    phases, errors = [], []
    for i, entry in enumerate(raw.get("phases") or [], 1):
        try:
            phases.append(_parse_entry(entry))
        except (KeyError, ValueError, TypeError) as exc:
            errors.append(f"entry {i} ({entry.get('name', '?') if isinstance(entry, dict) else entry}): {exc}")
    return Calendar(sorted(phases, key=lambda p: p.start), errors, path)


def resolve_items(conn: sqlite3.Connection, cal: Calendar) -> None:
    """Turn item names or ids in the calendar into item ids (case-insensitive exact names)."""
    by_name = {r[1].lower(): r[0] for r in conn.execute("SELECT item_id, name FROM items")}
    known_ids = set(by_name.values())
    for p in cal.phases:
        p.item_ids, p.unresolved = [], []
        for ref in p.item_refs:
            item_id = ref if isinstance(ref, int) else by_name.get(str(ref).lower())
            if item_id in known_ids:
                p.item_ids.append(item_id)
            else:
                p.unresolved.append(str(ref))


def category_items(conn: sqlite3.Connection, categories: list[str]) -> list[int]:
    ids: set[int] = set()
    for c in categories:
        cls, sub = CATEGORIES[c]
        sql, args = ("SELECT item_id FROM items WHERE cls=?", [cls]) if sub is None else \
            ("SELECT item_id FROM items WHERE cls=? AND sub=?", [cls, sub])
        ids.update(r[0] for r in conn.execute(sql, args))
    return sorted(ids)


def phase_items(conn: sqlite3.Connection, phase: Phase) -> list[int]:
    return sorted(set(phase.item_ids) | set(category_items(conn, phase.categories)))


# --- market index -------------------------------------------------------------------------


def _daily_prices(conn: sqlite3.Connection, house: int, item_ids: list[int] | None) -> dict[int, dict[int, float]]:
    sql = "SELECT item_id, day, mkt FROM prices_daily WHERE house_id=? AND mkt > 0"
    args: list[Any] = [house]
    if item_ids is not None:
        sql += f" AND item_id IN ({','.join('?' * len(item_ids))})"
        args += item_ids
    out: dict[int, dict[int, float]] = {}
    for item, day, mkt in conn.execute(sql, args):
        out.setdefault(item, {})[day] = mkt
    return out


def chained_index(prices: dict[int, dict[int, float]], min_items: int = 5) -> list[tuple[int, float]]:
    """Index starting at 1.0: each day moves by the median log change of the items priced both
    on that day and the day before. Days with fewer than `min_items` such items repeat the last value.
    """
    days = sorted({d for series in prices.values() for d in series})
    if not days:
        return []
    level, out = 1.0, [(days[0], 1.0)]
    for prev, day in zip(days, days[1:]):
        changes = [
            math.log(s[day] / s[prev]) for s in prices.values() if day in s and prev in s
        ]
        if len(changes) >= min_items:
            level *= math.exp(median(changes))
        out.append((day, level))
    return out


def market_index(conn: sqlite3.Connection, house: int, min_sold_per_day: float = 5.0) -> list[tuple[int, float]]:
    """Index over items that actually trade (TSM sold_per_day >= min), so junk does not drive it."""
    liquid = [r[0] for r in conn.execute(
        "SELECT item_id FROM tsm_stats WHERE sold_per_day >= ?", (min_sold_per_day,))]
    return chained_index(_daily_prices(conn, house, liquid))


def group_index(conn: sqlite3.Connection, house: int, item_ids: list[int]) -> list[tuple[int, float]]:
    if not item_ids:
        return []
    return chained_index(_daily_prices(conn, house, item_ids), min_items=1 if len(item_ids) < 5 else 3)


def daily_rate(index: list[tuple[int, float]], days: int = 7) -> float | None:
    """Average change per day over the last `days` days of an index."""
    if len(index) <= days:
        return None
    (_, a), (_, b) = index[-days - 1], index[-1]
    return (b / a) ** (1 / days) - 1 if a > 0 else None


# --- price moves around a past phase ------------------------------------------------------


def _at(index: list[tuple[int, float]], day: int) -> float | None:
    """Index value on `day`, or the last value before it (None if the index starts later)."""
    best = None
    for d, v in index:
        if d > day:
            break
        best = v
    return best


def window_change(index: list[tuple[int, float]], start: int, end: int) -> float | None:
    if not index or end > index[-1][0] or start < index[0][0]:
        return None
    a, b = _at(index, start), _at(index, end)
    return b / a - 1 if a and b else None


# (label, days from start, days to end); None as the end means "the latest day we have".
WINDOWS = (("-14d → 0", -14, 0), ("-7d → 0", -7, 0), ("0 → +7d", 0, 7), ("0 → +14d", 0, 14), ("0 → i dag", 0, None))


def event_study(conn: sqlite3.Connection, house: int, phase: Phase) -> list[dict[str, Any]]:
    """For the phase's categories and named items: price change in windows around its start,
    and the same change in excess of the market index."""
    market = market_index(conn, house)
    groups = [(f"kategori: {c}", category_items(conn, [c])) for c in phase.categories]
    groups += [(name, [i]) for name, i in _item_names(conn, phase.item_ids)]
    rows = []
    for label, ids in groups:
        idx = group_index(conn, house, ids)
        row: dict[str, Any] = {"label": label, "n_items": len(ids), "price_now": _median_mkt_now(conn, house, ids)}
        for key, a, b in WINDOWS:
            start = phase.start + a * DAY
            end = phase.start + b * DAY if b is not None else (idx[-1][0] if idx else start)
            change = window_change(idx, start, end) if end > start else None
            mkt = window_change(market, start, end) if end > start else None
            row[key] = change
            row[key + " ex"] = None if change is None or mkt is None else (1 + change) / (1 + mkt) - 1
        rows.append(row)
    return rows


def _median_mkt_now(conn: sqlite3.Connection, house: int, ids: list[int]) -> float | None:
    """Median current market value of a group: shows whether a % move is gold or copper."""
    if not ids:
        return None
    q = f"SELECT mkt FROM item_metrics WHERE house_id=? AND mkt>0 AND item_id IN ({','.join('?' * len(ids))})"
    values = [r[0] for r in conn.execute(q, [house, *ids])]
    return median(values) if values else None


def _item_names(conn: sqlite3.Connection, ids: list[int]) -> list[tuple[str, int]]:
    if not ids:
        return []
    q = f"SELECT name, item_id FROM items WHERE item_id IN ({','.join('?' * len(ids))}) ORDER BY name"
    return [(r[0], r[1]) for r in conn.execute(q, ids)]


# --- candidates for an upcoming phase ------------------------------------------------------


def candidates(
    conn: sqlite3.Connection, house: int, phase: Phase, now: int, min_liquidity: float = 0.2
) -> list[dict[str, Any]]:
    """Items the phase names or covers, with how cheap they are against their own 30-day median
    and how they move against the market. Sorted cheapest-against-history first; named items
    (not only category members) come before others at equal footing via the `named` flag."""
    ids = phase_items(conn, phase)
    if not ids:
        return []
    market_rate = daily_rate(market_index(conn, house))
    named = set(phase.item_ids)
    med30 = _median_30d(conn, house, ids, now)
    q = (
        "SELECT m.*, i.name, i.quality "
        f"FROM item_metrics m JOIN items i USING (item_id) WHERE m.house_id=? AND m.item_id IN ({','.join('?' * len(ids))})"
    )
    out = []
    for r in conn.execute(q, [house, *ids]):
        if (r["liquidity"] or 0) < min_liquidity and r["item_id"] not in named:
            continue
        m30 = med30.get(r["item_id"])
        out.append({
            "item_id": r["item_id"], "name": r["name"], "quality": r["quality"], "named": r["item_id"] in named,
            "mkt": r["mkt"], "median_30d": m30, "vs_30d": (r["mkt"] / m30 - 1) if m30 and r["mkt"] else None,
            "trend": r["trend"],
            "excess_trend": None if r["trend"] is None or market_rate is None else r["trend"] - market_rate,
            "qty": r["qty"], "sold_per_day": r["sold_per_day"], "sold_source": r["sold_source"], "liquidity": r["liquidity"], "cv_14d": r["cv_14d"],
        })
    return sorted(out, key=lambda c: (not c["named"], c["vs_30d"] if c["vs_30d"] is not None else 9))


def _median_30d(conn: sqlite3.Connection, house: int, ids: list[int], now: int) -> dict[int, float]:
    q = (f"SELECT item_id, mkt FROM prices_daily WHERE house_id=? AND day>=? AND mkt>0 "
         f"AND item_id IN ({','.join('?' * len(ids))})")
    values: dict[int, list[float]] = {}
    for item, mkt in conn.execute(q, [house, now - 30 * DAY, *ids]):
        values.setdefault(item, []).append(mkt)
    return {k: median(v) for k, v in values.items()}


def holding_cost(market_rate: float | None, days: float) -> float | None:
    """What the market drift alone does to a held item over `days` (e.g. -0.25 = 25 % less)."""
    if market_rate is None or days <= 0:
        return None
    return (1 + market_rate) ** days - 1


# --- which items deserve hourly history -----------------------------------------------------


def hourly_selection(conn: sqlite3.Connection, house: int, cal: Calendar, now: int, limit: int) -> list[int]:
    """Items to fetch hourly history for: named in upcoming phases first, then the most-sold
    items of upcoming phases' categories, then the most-sold items overall, up to `limit`."""
    upcoming = [p for p in cal.phases if not p.is_past(now)]
    named = [i for p in upcoming for i in p.item_ids]
    cats = [c for p in upcoming for c in p.categories]
    by_sales = [r[0] for r in conn.execute(
        "SELECT m.item_id FROM item_metrics m LEFT JOIN tsm_stats t USING (item_id) "
        "WHERE m.house_id=? ORDER BY COALESCE(t.sold_per_day, 0) DESC", (house,))]
    in_cats = set(category_items(conn, cats))
    ordered = named + [i for i in by_sales if i in in_cats] + by_sales
    seen: dict[int, None] = {}
    for i in ordered:
        seen.setdefault(i, None)
        if len(seen) >= limit:
            break
    return list(seen)
