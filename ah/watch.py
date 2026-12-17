"""Watchlist: items you follow, the rules that raise an alert, and recording alerts.

Rules per watched item (each optional, in copper / as a fraction):
- buy:      lowest buyout <= buy_below   (a unit you can buy now is at or under your price)
- sell:     lowest buyout >= sell_above  (even the cheapest listing is at or over your price)
- discount: market value at least min_discount under the typical price

The collector calls record_alerts after every stored scan. A rule that keeps holding raises one
alert per `cooldown` (default 24 h) per item and house, not one per hour.
"""

from __future__ import annotations

import logging
import sqlite3
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("ah.watch")

RULE_LABEL = {"buy": "Kjøp", "sell": "Selg", "discount": "Rabatt"}


@dataclass(frozen=True)
class Watch:
    id: int
    item_id: int
    faction: str | None
    buy_below: float | None = None
    sell_above: float | None = None
    min_discount: float | None = None
    note: str = ""


@dataclass(frozen=True)
class Hit:
    rule: str
    value: float
    threshold: float


def check(w: Watch, minp: float | None, discount_mkt: float | None) -> list[Hit]:
    """Which rules of one watch hold for one house's current numbers."""
    hits = []
    if w.buy_below is not None and minp is not None and minp <= w.buy_below:
        hits.append(Hit("buy", minp, w.buy_below))
    if w.sell_above is not None and minp is not None and minp >= w.sell_above:
        hits.append(Hit("sell", minp, w.sell_above))
    if w.min_discount is not None and discount_mkt is not None and discount_mkt >= w.min_discount:
        hits.append(Hit("discount", discount_mkt, w.min_discount))
    return hits


def describe(rule: str, value: float, threshold: float) -> str:
    if rule == "discount":
        return f"{value * 100:.0f} % under typisk pris (grense {threshold * 100:.0f} %)"
    sign = "≤" if rule == "buy" else "≥"
    return f"laveste {value / 10000:.2f}g {sign} {threshold / 10000:.2f}g"


# --- storage ----------------------------------------------------------------------------------


def _row(r: sqlite3.Row) -> Watch:
    return Watch(r["id"], r["item_id"], r["faction"], r["buy_below"], r["sell_above"], r["min_discount"], r["note"] or "")


def watches(conn: sqlite3.Connection) -> list[Watch]:
    return [_row(r) for r in conn.execute("SELECT * FROM watchlist ORDER BY id")]


def watched_ids(conn: sqlite3.Connection) -> set[int]:
    return {r[0] for r in conn.execute("SELECT DISTINCT item_id FROM watchlist")}


def save(conn: sqlite3.Connection, item_id: int, faction: str | None, buy_below: float | None,
         sell_above: float | None, min_discount: float | None, note: str = "") -> None:
    """Add a watch, or replace the one for the same item and house."""
    with conn:
        conn.execute(
            "INSERT INTO watchlist (item_id, faction, buy_below, sell_above, min_discount, note, created_at) "
            "VALUES (?,?,?,?,?,?,?) ON CONFLICT(item_id, faction) DO UPDATE SET buy_below=excluded.buy_below, "
            "sell_above=excluded.sell_above, min_discount=excluded.min_discount, note=excluded.note",
            (item_id, faction, buy_below, sell_above, min_discount, note, int(time.time())),
        )


def remove(conn: sqlite3.Connection, watch_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM alerts WHERE watch_id=?", (watch_id,))
        conn.execute("DELETE FROM watchlist WHERE id=?", (watch_id,))


def mark_seen(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("UPDATE alerts SET seen=1 WHERE seen=0")


def unseen_count(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COUNT(*) FROM alerts WHERE seen=0").fetchone()[0]


def recent_alerts(conn: sqlite3.Connection, limit: int = 50) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT a.*, i.name, i.quality, h.faction FROM alerts a JOIN items i USING (item_id) "
        "JOIN houses h USING (house_id) ORDER BY a.created_at DESC, a.id DESC LIMIT ?", (limit,)
    ).fetchall()


# --- evaluation -------------------------------------------------------------------------------


def current(conn: sqlite3.Connection, houses: dict[str, int]) -> list[dict[str, Any]]:
    """Every watch x house it applies to, with the house's numbers and which rules hold now."""
    out = []
    for w in watches(conn):
        for faction, house in houses.items():
            if w.faction and w.faction != faction:
                continue
            m = conn.execute("SELECT * FROM item_metrics WHERE house_id=? AND item_id=?", (house, w.item_id)).fetchone()
            hits = check(w, m["minp"], m["discount_mkt"]) if m else []
            out.append({"watch": w, "faction": faction, "house": house, "m": m, "hits": hits})
    return out


def record_alerts(conn: sqlite3.Connection, houses: dict[str, int], now: int | None = None,
                  cooldown: int = 86_400) -> list[dict[str, Any]]:
    """Store an alert for each rule that holds, unless the same one was raised within `cooldown`."""
    now = now or int(time.time())
    new = []
    for row in current(conn, houses):
        for hit in row["hits"]:
            if _recent(conn, row["watch"].id, row["house"], hit.rule, now - cooldown):
                continue
            with conn:
                conn.execute(
                    "INSERT INTO alerts (watch_id, house_id, item_id, rule, value, threshold, scan_ts, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?)",
                    (row["watch"].id, row["house"], row["watch"].item_id, hit.rule, hit.value, hit.threshold,
                     row["m"]["ts"], now),
                )
            new.append({**row, "hit": hit})
    return new


def _recent(conn: sqlite3.Connection, watch_id: int, house: int, rule: str, since: int) -> bool:
    return conn.execute(
        "SELECT 1 FROM alerts WHERE watch_id=? AND house_id=? AND rule=? AND created_at>?",
        (watch_id, house, rule, since),
    ).fetchone() is not None


def notify_macos(conn: sqlite3.Connection, new: list[dict[str, Any]]) -> None:
    """One macOS notification summing up new alerts (opt-in: watchlist.notify_macos in config)."""
    if not new or sys.platform != "darwin":
        return
    names = {r[0]: r[1] for r in conn.execute("SELECT item_id, name FROM items")}
    lines = [f"{RULE_LABEL[a['hit'].rule]}: {names.get(a['watch'].item_id, a['watch'].item_id)}" for a in new[:4]]
    more = f" (+{len(new) - 4})" if len(new) > 4 else ""
    text = "; ".join(lines) + more
    script = f'display notification "{_esc(text)}" with title "AH R&D" subtitle "{len(new)} nye varsler"'
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=10, capture_output=True)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("macOS notification failed: %s", exc)


def _esc(text: str) -> str:
    return text.replace("\\", "\\\\").replace('"', '\\"')
