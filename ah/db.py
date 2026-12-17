"""SQLite storage: schema, writes and the hourly -> daily rollup.

Storage choices (see README, "Data and its limits"):
- prices_hourly keeps every plain item (no random-suffix variant) once per Blizzard scan, for
  `hourly_retention_days`; older rows are folded into prices_daily and dropped.
- prices_daily keeps one row per item and day for good. Days we saw live are rolled up from our
  own hourly rows; older days come from Umbral's /history backfill. Live wins over backfill.
- Random-suffix variants ("of the Bear", ~80 % of all rows) are kept only as the latest scan in
  variants_latest: they are gear, not trade goods, and would multiply the database fivefold.
"""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

SCHEMA_VERSION = 2

SCHEMA = """
CREATE TABLE IF NOT EXISTS houses (
    house_id INTEGER PRIMARY KEY,
    region   TEXT NOT NULL,
    set_key  TEXT NOT NULL,
    ruleset  TEXT,
    label    TEXT,
    faction  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS items (
    item_id    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    quality    INTEGER,
    icon       TEXT,
    cls        INTEGER,
    sub        INTEGER,
    ilvl       INTEGER,
    req        INTEGER,
    inv        INTEGER,
    updated_at INTEGER NOT NULL
);

-- TSM's region-wide sales figures, as Umbral passes them on (latest value per item).
CREATE TABLE IF NOT EXISTS tsm_stats (
    item_id      INTEGER PRIMARY KEY,
    sold_per_day REAL,
    sale_rate    REAL,
    avg_sale     INTEGER,
    updated_at   INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS snapshots (
    id         INTEGER PRIMARY KEY,
    house_id   INTEGER NOT NULL,
    ts         INTEGER NOT NULL,   -- Blizzard publish time
    scanned    INTEGER,            -- Umbral read time
    fetched_at INTEGER NOT NULL,   -- our read time
    source     TEXT NOT NULL,      -- live | backfill
    row_count  INTEGER NOT NULL,
    UNIQUE (house_id, ts, source)
);

CREATE TABLE IF NOT EXISTS prices_hourly (
    house_id INTEGER NOT NULL,
    item_id  INTEGER NOT NULL,
    ts       INTEGER NOT NULL,
    minp     INTEGER,
    mkt      INTEGER,
    med      INTEGER,
    qty      INTEGER,
    n        INTEGER,
    PRIMARY KEY (house_id, item_id, ts)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS prices_daily (
    house_id INTEGER NOT NULL,
    item_id  INTEGER NOT NULL,
    day      INTEGER NOT NULL,     -- unix seconds of 00:00 UTC
    minp     INTEGER,
    mkt      INTEGER,
    med      INTEGER,
    qty      REAL,
    n        REAL,                 -- NULL for backfilled days (/history has no auction count)
    scans    INTEGER,              -- hourly scans behind a live row; NULL for backfill
    source   TEXT NOT NULL,        -- live | backfill
    PRIMARY KEY (house_id, item_id, day)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS variants_latest (
    house_id INTEGER NOT NULL,
    item_id  INTEGER NOT NULL,
    bkey     TEXT NOT NULL,
    sfx      TEXT,
    ts       INTEGER NOT NULL,
    minp     INTEGER,
    mkt      INTEGER,
    med      INTEGER,
    qty      INTEGER,
    n        INTEGER,
    PRIMARY KEY (house_id, item_id, bkey)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS recipes (
    spell      INTEGER PRIMARY KEY,
    recipe     INTEGER,
    name       TEXT NOT NULL,
    profession TEXT NOT NULL,
    product    INTEGER,
    qty        REAL,
    skill      INTEGER,
    yellow     INTEGER,
    grey       INTEGER
);

CREATE TABLE IF NOT EXISTS recipe_reagents (
    spell   INTEGER NOT NULL REFERENCES recipes(spell) ON DELETE CASCADE,
    item_id INTEGER NOT NULL,
    qty     REAL NOT NULL,
    PRIMARY KEY (spell, item_id)
) WITHOUT ROWID;

-- Derived measures per item, recomputed after every collect (ah/analysis.py). Safe to drop.
CREATE TABLE IF NOT EXISTS item_metrics (
    house_id         INTEGER NOT NULL,
    item_id          INTEGER NOT NULL,
    computed_at      INTEGER NOT NULL,
    ts               INTEGER NOT NULL,  -- scan the "now" values come from
    minp             INTEGER,
    mkt              INTEGER,
    med              INTEGER,
    qty              INTEGER,
    n                INTEGER,
    ma_24h           REAL,              -- mean market value, last 24 h of scans
    ma_7d            REAL,              -- mean daily market value, last 7 days
    typical_price    REAL,              -- median daily market value, last 7 days
    discount         REAL,              -- 1 - minp / typical_price (0.2 = 20 % under typical); one unit can drive it
    discount_mkt     REAL,              -- 1 - mkt / typical_price: the cheapest 15 % of units, harder to fake
    cv_14d           REAL,              -- coefficient of variation of daily market value, 14 days
    chg_24h          REAL,              -- market value vs. 24 h ago (fraction)
    chg_7d           REAL,              -- market value vs. 7 days ago (fraction)
    trend            REAL,              -- change per day, log-linear fit over 7 full days (metrics.trend)
    est_sold_per_day REAL,              -- OUR estimate from quantity drops (see metrics.turnover_estimate)
    est_hours        REAL,              -- hours of scans behind that estimate
    tsm_sold_per_day REAL,              -- TSM region figure via Umbral
    sale_rate        REAL,              -- TSM: share of auctions that sell
    sold_per_day     REAL,              -- the figure used: ours or TSM's (metrics.choose_sold_per_day)
    sold_source      TEXT,              -- egen | tsm
    liquidity        REAL,              -- 0..1, metrics.liquidity_factor
    PRIMARY KEY (house_id, item_id)
) WITHOUT ROWID;

-- Items you follow. faction NULL = every configured house. Prices in copper; NULL = rule off.
CREATE TABLE IF NOT EXISTS watchlist (
    id           INTEGER PRIMARY KEY,
    item_id      INTEGER NOT NULL,
    faction      TEXT,
    buy_below    INTEGER,           -- alert when the lowest buyout is at or under this
    sell_above   INTEGER,           -- alert when the lowest buyout is at or over this
    min_discount REAL,              -- alert when the market value is this far under typical (0.2 = 20 %)
    note         TEXT,
    created_at   INTEGER NOT NULL,
    UNIQUE (item_id, faction)
);

-- Alerts raised by the collector (ah/watch.py). One per rule, item and house per cooldown.
CREATE TABLE IF NOT EXISTS alerts (
    id         INTEGER PRIMARY KEY,
    watch_id   INTEGER NOT NULL REFERENCES watchlist(id) ON DELETE CASCADE,
    house_id   INTEGER NOT NULL,
    item_id    INTEGER NOT NULL,
    rule       TEXT NOT NULL,      -- buy | sell | discount
    value      REAL,
    threshold  REAL,
    scan_ts    INTEGER NOT NULL,
    created_at INTEGER NOT NULL,
    seen       INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_alerts_key ON alerts(watch_id, house_id, rule, created_at);

CREATE INDEX IF NOT EXISTS idx_recipes_product ON recipes(product);
CREATE INDEX IF NOT EXISTS idx_reagents_item ON recipe_reagents(item_id);
CREATE INDEX IF NOT EXISTS idx_hourly_ts ON prices_hourly(house_id, ts);
"""

DAY = 86_400


def connect(path: Path | str) -> sqlite3.Connection:
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA synchronous=NORMAL")
    if conn.execute("PRAGMA user_version").fetchone()[0] < SCHEMA_VERSION:
        # item_metrics is derived and rebuilt after every collect, so a new layout just drops it.
        conn.execute("DROP TABLE IF EXISTS item_metrics")
    conn.executescript(SCHEMA)
    conn.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
    return conn


def day_of(ts: int) -> int:
    return ts - ts % DAY


# --- houses / items / recipes ---------------------------------------------------------


def upsert_houses(conn: sqlite3.Connection, region: str, houses_answer: dict[str, Any]) -> None:
    rows = [
        (hid, region, s["set"], s.get("ruleset"), s.get("label"), faction)
        for s in houses_answer.get("sets", [])
        for faction, hid in (s.get("houses") or {}).items()
    ]
    with conn:
        conn.executemany(
            "INSERT INTO houses VALUES (?,?,?,?,?,?) ON CONFLICT(house_id) DO UPDATE SET "
            "region=excluded.region, set_key=excluded.set_key, ruleset=excluded.ruleset, "
            "label=excluded.label, faction=excluded.faction",
            rows,
        )


def house_id(conn: sqlite3.Connection, region: str, set_key: str, faction: str) -> int | None:
    row = conn.execute(
        "SELECT house_id FROM houses WHERE region=? AND set_key=? AND faction=?",
        (region, set_key, faction),
    ).fetchone()
    return row["house_id"] if row else None


def _upsert_items(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]], now: int) -> None:
    conn.executemany(
        "INSERT INTO items VALUES (:id,:name,:q,:icon,:cls,:sub,:ilvl,:req,:inv,:now) "
        "ON CONFLICT(item_id) DO UPDATE SET name=excluded.name, quality=excluded.quality, "
        "icon=excluded.icon, cls=excluded.cls, sub=excluded.sub, ilvl=excluded.ilvl, "
        "req=excluded.req, inv=excluded.inv, updated_at=excluded.updated_at",
        ({**_item_defaults(r), "now": now} for r in rows),
    )


def _item_defaults(row: dict[str, Any]) -> dict[str, Any]:
    keys = ("id", "name", "q", "icon", "cls", "sub", "ilvl", "req", "inv")
    return {k: row.get(k) for k in keys}


def _upsert_tsm(conn: sqlite3.Connection, rows: Iterable[dict[str, Any]], now: int) -> None:
    conn.executemany(
        "INSERT INTO tsm_stats VALUES (?,?,?,?,?) ON CONFLICT(item_id) DO UPDATE SET "
        "sold_per_day=excluded.sold_per_day, sale_rate=excluded.sale_rate, "
        "avg_sale=excluded.avg_sale, updated_at=excluded.updated_at",
        (
            (r["id"], r.get("sold_per_day"), r.get("sale_rate"), r.get("avg_sale"), now)
            for r in rows
            if r.get("sold_per_day") is not None or r.get("sale_rate") is not None
        ),
    )


def replace_recipes(conn: sqlite3.Connection, recipes: list[dict[str, Any]]) -> int:
    with conn:
        conn.execute("DELETE FROM recipe_reagents")
        conn.execute("DELETE FROM recipes")
        for r in recipes:
            if r.get("spell") is None:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO recipes VALUES (?,?,?,?,?,?,?,?,?)",
                (r["spell"], r.get("recipe"), r["name"], r["profession"], r.get("product"),
                 r.get("qty") or 1, r.get("skill"), r.get("yellow"), r.get("grey")),
            )
            conn.executemany(
                "INSERT OR REPLACE INTO recipe_reagents VALUES (?,?,?)",
                ((r["spell"], item, qty) for item, qty in r.get("reagents") or []),
            )
    return conn.execute("SELECT COUNT(*) FROM recipes").fetchone()[0]


# --- snapshots --------------------------------------------------------------------------


def has_snapshot(conn: sqlite3.Connection, house: int, ts: int, source: str = "live") -> bool:
    row = conn.execute(
        "SELECT 1 FROM snapshots WHERE house_id=? AND ts=? AND source=?", (house, ts, source)
    ).fetchone()
    return row is not None


def store_live_snapshot(
    conn: sqlite3.Connection, house: int, ts: int, scanned: int, rows: list[dict[str, Any]],
    now: int | None = None,
) -> bool:
    """Store one /items scan. Returns False (and writes nothing) if this scan is already stored."""
    now = now or int(time.time())
    if has_snapshot(conn, house, ts):
        return False
    plain = [r for r in rows if not r.get("bkey")]
    variants = [r for r in rows if r.get("bkey")]
    with conn:
        conn.execute(
            "INSERT INTO snapshots (house_id, ts, scanned, fetched_at, source, row_count) "
            "VALUES (?,?,?,?, 'live', ?)",
            (house, ts, scanned, now, len(rows)),
        )
        _upsert_items(conn, _unique_items(rows), now)
        _upsert_tsm(conn, _unique_items(rows), now)
        conn.executemany(
            "INSERT OR REPLACE INTO prices_hourly VALUES (?,?,?,?,?,?,?,?)",
            ((house, r["id"], ts, r.get("minp"), r.get("mkt"), r.get("med"), r.get("qty"), r.get("n"))
             for r in plain),
        )
        conn.execute("DELETE FROM variants_latest WHERE house_id=?", (house,))
        conn.executemany(
            "INSERT OR REPLACE INTO variants_latest VALUES (?,?,?,?,?,?,?,?,?,?)",
            ((house, r["id"], r["bkey"], r.get("sfx"), ts, r.get("minp"), r.get("mkt"),
              r.get("med"), r.get("qty"), r.get("n")) for r in variants),
        )
    return True


def _unique_items(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """One row per item id, preferring the plain (bkey='') row when there is one."""
    seen: dict[int, dict[str, Any]] = {}
    for r in rows:
        if r["id"] not in seen or not r.get("bkey"):
            seen[r["id"]] = r
    return list(seen.values())


# --- daily history ----------------------------------------------------------------------


def store_backfill(conn: sqlite3.Connection, history: dict[str, Any], now: int | None = None) -> int:
    """Store Umbral's daily whole-house history. Never overwrites days we rolled up ourselves."""
    now = now or int(time.time())
    house = int(history["house"])
    fields = history["fields"]
    days = history["days"]
    idx = {f: fields.index(f) for f in ("minp", "mkt", "med", "qty")}
    rows = [
        (house, int(item), day, v[idx["minp"]], v[idx["mkt"]], v[idx["med"]], v[idx["qty"]])
        for item, values in history["items"].items()
        for day, v in zip(days, values)
        if v is not None
    ]
    with conn:
        cur = conn.executemany(
            "INSERT INTO prices_daily (house_id, item_id, day, minp, mkt, med, qty, n, scans, source) "
            "VALUES (?,?,?,?,?,?,?, NULL, NULL, 'backfill') "
            "ON CONFLICT(house_id, item_id, day) DO UPDATE SET "
            "minp=excluded.minp, mkt=excluded.mkt, med=excluded.med, qty=excluded.qty "
            "WHERE prices_daily.source='backfill'",
            rows,
        )
        conn.execute(
            "INSERT OR IGNORE INTO snapshots (house_id, ts, scanned, fetched_at, source, row_count) "
            "VALUES (?,?,?,?, 'backfill', ?)",
            (house, int(history.get("ts") or now), None, now, len(rows)),
        )
    return cur.rowcount


def store_hourly_backfill(conn: sqlite3.Connection, house: int, item_id: int, answer: dict[str, Any]) -> int:
    """Store Umbral's hourly points of one item (/history/{id}?period=7d).

    Our own scans win: a point is only added where we have no row for that hour. Backfilled rows
    have n = NULL (the history has no auction count). Daily rows are not touched: Umbral's daily
    history already covers those days.
    """
    fields = answer["fields"]
    idx = {f: fields.index(f) for f in ("ts", "minp", "mkt", "med", "qty")}
    rows = [
        (house, item_id, p[idx["ts"]], p[idx["minp"]], p[idx["mkt"]], p[idx["med"]], p[idx["qty"]])
        for p in answer.get("points", [])
    ]
    with conn:
        cur = conn.executemany(
            "INSERT OR IGNORE INTO prices_hourly (house_id, item_id, ts, minp, mkt, med, qty, n) "
            "VALUES (?,?,?,?,?,?,?, NULL)",
            rows,
        )
    return cur.rowcount


def rollup_days(conn: sqlite3.Connection, house: int, days: Iterable[int]) -> None:
    """Fold hourly rows of the given days into prices_daily (source='live')."""
    with conn:
        for day in sorted(set(days)):
            conn.execute(
                """
                INSERT INTO prices_daily (house_id, item_id, day, minp, mkt, med, qty, n, scans, source)
                SELECT house_id, item_id, ?, MIN(minp), CAST(AVG(mkt) AS INTEGER),
                       CAST(AVG(med) AS INTEGER), AVG(qty), AVG(n), COUNT(*), 'live'
                FROM prices_hourly
                WHERE house_id=? AND ts>=? AND ts<?
                GROUP BY item_id
                ON CONFLICT(house_id, item_id, day) DO UPDATE SET
                    minp=excluded.minp, mkt=excluded.mkt, med=excluded.med, qty=excluded.qty,
                    n=excluded.n, scans=excluded.scans, source='live'
                """,
                (day, house, day, day + DAY),
            )


def prune_hourly(conn: sqlite3.Connection, house: int, retention_days: int, now: int | None = None) -> int:
    """Drop hourly rows older than the retention window, after making sure their days are rolled up."""
    now = now or int(time.time())
    cutoff = day_of(now) - retention_days * DAY
    old_days = [
        r[0] for r in conn.execute(
            "SELECT DISTINCT ts - ts % ? FROM prices_hourly WHERE house_id=? AND ts<?",
            (DAY, house, cutoff),
        )
    ]
    if not old_days:
        return 0
    rollup_days(conn, house, old_days)
    with conn:
        cur = conn.execute("DELETE FROM prices_hourly WHERE house_id=? AND ts<?", (house, cutoff))
    return cur.rowcount
