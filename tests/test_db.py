from __future__ import annotations

from ah import db
from tests.conftest import item_row

DAY = db.DAY
T0 = 1_797_465_600  # 2026-12-17 00:00 UTC


def test_live_snapshot_splits_plain_items_from_variants(conn):
    rows = [item_row(1, 500), item_row(2, 900, bkey="123"), item_row(2, 800)]
    assert db.store_live_snapshot(conn, 111, T0 + 3600, T0 + 3700, rows, now=T0)
    hourly = conn.execute("SELECT item_id, minp FROM prices_hourly ORDER BY item_id").fetchall()
    assert [tuple(r) for r in hourly] == [(1, 500), (2, 800)]
    variants = conn.execute("SELECT item_id, bkey, minp FROM variants_latest").fetchall()
    assert [tuple(r) for r in variants] == [(2, "123", 900)]
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 2


def test_same_scan_is_stored_once(conn):
    rows = [item_row(1, 500)]
    assert db.store_live_snapshot(conn, 111, T0, T0, rows, now=T0)
    assert not db.store_live_snapshot(conn, 111, T0, T0, rows, now=T0)
    assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == 1


def test_variants_latest_holds_only_the_newest_scan(conn):
    db.store_live_snapshot(conn, 111, T0, T0, [item_row(2, 900, bkey="a")], now=T0)
    db.store_live_snapshot(conn, 111, T0 + 3600, T0, [item_row(2, 950, bkey="b")], now=T0)
    assert [r["bkey"] for r in conn.execute("SELECT bkey FROM variants_latest")] == ["b"]


def test_rollup_takes_lowest_min_and_averages_the_rest(conn):
    for hour, (minp, qty) in enumerate([(500, 10), (300, 20), (400, 30)]):
        db.store_live_snapshot(conn, 111, T0 + hour * 3600, T0, [item_row(1, minp, qty)], now=T0)
    db.rollup_days(conn, 111, [T0])
    row = conn.execute("SELECT * FROM prices_daily WHERE item_id=1").fetchone()
    assert row["minp"] == 300
    assert row["mkt"] == 500  # avg of 600, 400, 500
    assert row["qty"] == 20
    assert row["scans"] == 3 and row["source"] == "live"


def history_answer(values_by_item, days):
    return {"house": 111, "ts": days[-1], "days": days, "fields": ["minp", "mkt", "med", "qty"],
            "items": values_by_item}


def test_backfill_never_overwrites_a_live_day(conn):
    db.store_live_snapshot(conn, 111, T0 + 3600, T0, [item_row(1, 500)], now=T0)
    db.rollup_days(conn, 111, [T0])
    hist = history_answer({"1": [[100, 110, 120, 5], [999, 999, 999, 9]]}, [T0 - DAY, T0])
    db.store_backfill(conn, hist, now=T0)
    by_day = {r["day"]: (r["minp"], r["source"]) for r in conn.execute("SELECT * FROM prices_daily")}
    assert by_day == {T0 - DAY: (100, "backfill"), T0: (500, "live")}


def test_backfill_skips_days_without_listings(conn):
    hist = history_answer({"1": [None, [100, 110, 120, 5]]}, [T0 - DAY, T0])
    db.store_backfill(conn, hist, now=T0)
    assert conn.execute("SELECT COUNT(*) FROM prices_daily").fetchone()[0] == 1


def test_prune_rolls_up_then_drops_old_hourly_rows(conn):
    old = T0 - 40 * DAY
    db.store_live_snapshot(conn, 111, old + 3600, old, [item_row(1, 700)], now=old)
    db.store_live_snapshot(conn, 111, T0 + 3600, T0, [item_row(1, 500)], now=T0)
    dropped = db.prune_hourly(conn, 111, retention_days=30, now=T0 + 7200)
    assert dropped == 1
    assert [r["ts"] for r in conn.execute("SELECT ts FROM prices_hourly")] == [T0 + 3600]
    kept = conn.execute("SELECT minp FROM prices_daily WHERE day=?", (old,)).fetchone()
    assert kept["minp"] == 700


def test_recipes_are_replaced_with_reagents(conn):
    recipes = [{"spell": 17187, "recipe": 9840, "name": "Transmute: Arcanite", "profession": "alchemy",
                "product": 12360, "qty": 1, "reagents": [[12359, 1], [12363, 1]],
                "skill": 275, "yellow": 275, "grey": 290},
               {"spell": None, "name": "broken", "profession": "x"}]
    assert db.replace_recipes(conn, recipes) == 1
    assert conn.execute("SELECT COUNT(*) FROM recipe_reagents").fetchone()[0] == 2


def test_hourly_backfill_fills_gaps_but_never_replaces_our_scans(conn):
    db.store_live_snapshot(conn, 111, T0 + 3600, T0, [item_row(1, 500)], now=T0)
    answer = {"fields": ["ts", "minp", "mkt", "med", "qty"],
              "points": [[T0, 400, 410, 420, 9], [T0 + 3600, 999, 999, 999, 99]]}
    assert db.store_hourly_backfill(conn, 111, 1, answer) == 1
    rows = {r["ts"]: (r["minp"], r["n"]) for r in conn.execute("SELECT * FROM prices_hourly")}
    assert rows[T0] == (400, None)          # gap filled, no auction count in history
    assert rows[T0 + 3600][0] == 500        # our own scan kept
