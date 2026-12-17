"""Hourly collector and first-run backfill.

`collect` makes one /items call per configured house: Blizzard publishes each house about once an
hour, so calling more often only returns the same scan (which we detect by its `ts` and skip).
`backfill` makes one /history call per house plus one /recipes call.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from dataclasses import dataclass

from . import analysis, db
from .client import ApiError, UmbralClient
from .config import Config

log = logging.getLogger("ah.collector")


@dataclass
class HouseResult:
    faction: str
    house: int | None
    status: str  # stored | unchanged | error
    rows: int = 0
    ts: int | None = None
    error: str | None = None


def ensure_houses(conn: sqlite3.Connection, client: UmbralClient, cfg: Config) -> dict[str, int]:
    """Map each configured faction to its house id, asking /houses only when unknown."""
    found = {f: db.house_id(conn, cfg.region, cfg.set_key, f) for f in cfg.factions}
    if any(v is None for v in found.values()):
        db.upsert_houses(conn, cfg.region, client.houses())
        found = {f: db.house_id(conn, cfg.region, cfg.set_key, f) for f in cfg.factions}
    missing = [f for f, v in found.items() if v is None]
    if missing:
        raise ApiError(f"no house for set {cfg.set_key!r} and faction(s) {missing} in /houses")
    return {f: int(v) for f, v in found.items()}


def collect_house(
    conn: sqlite3.Connection, client: UmbralClient, cfg: Config, faction: str, now: int
) -> HouseResult:
    snap = client.items(cfg.set_key, faction)
    if not db.store_live_snapshot(conn, snap.house, snap.ts, snap.scanned, snap.rows, now=now):
        return HouseResult(faction, snap.house, "unchanged", ts=snap.ts)
    db.rollup_days(conn, snap.house, [db.day_of(snap.ts)])
    db.prune_hourly(conn, snap.house, cfg.hourly_retention_days, now=now)
    analysis.compute_house(conn, snap.house, cfg.analysis, now=now)
    return HouseResult(faction, snap.house, "stored", rows=len(snap.rows), ts=snap.ts)


def collect(conn: sqlite3.Connection, client: UmbralClient, cfg: Config) -> list[HouseResult]:
    houses = ensure_houses(conn, client, cfg)
    now = int(time.time())
    results = []
    for faction in cfg.factions:
        try:
            result = collect_house(conn, client, cfg, faction, now)
        except ApiError as exc:  # one failing house must not stop the other
            log.error("collect %s failed: %s", faction, exc)
            result = HouseResult(faction, houses.get(faction), "error", error=str(exc))
        log.info("collect %s house=%s %s rows=%s ts=%s",
                 result.faction, result.house, result.status, result.rows, result.ts)
        results.append(result)
    return results


def backfill(conn: sqlite3.Connection, client: UmbralClient, cfg: Config) -> dict[str, int]:
    """Load Umbral's daily history for each house and the recipe list."""
    houses = ensure_houses(conn, client, cfg)
    counts: dict[str, int] = {}
    for faction, house in houses.items():
        counts[faction] = db.store_backfill(conn, client.house_history(house))
        log.info("backfill %s house=%s daily rows=%s", faction, house, counts[faction])
    counts["recipes"] = db.replace_recipes(conn, client.recipes().get("recipes", []))
    log.info("backfill recipes=%s", counts["recipes"])
    return counts
