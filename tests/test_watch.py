from __future__ import annotations

import pytest

from ah import watch
from ah.watch import Watch

G = 10_000
T0 = 1_797_465_600


@pytest.mark.parametrize("w, minp, disc, rules", [
    (Watch(1, 1, None, buy_below=10 * G), 9 * G, None, ["buy"]),
    (Watch(1, 1, None, buy_below=10 * G), 10 * G, None, ["buy"]),       # at the price counts
    (Watch(1, 1, None, buy_below=10 * G), 11 * G, None, []),
    (Watch(1, 1, None, sell_above=20 * G), 21 * G, None, ["sell"]),
    (Watch(1, 1, None, sell_above=20 * G), 19 * G, None, []),
    (Watch(1, 1, None, min_discount=0.2), 5 * G, 0.25, ["discount"]),
    (Watch(1, 1, None, min_discount=0.2), 5 * G, 0.1, []),
    (Watch(1, 1, None, buy_below=10 * G, min_discount=0.2), 9 * G, 0.3, ["buy", "discount"]),
    (Watch(1, 1, None, buy_below=10 * G), None, None, []),               # not listed
    (Watch(1, 1, None), 1, 0.9, []),                                     # no rules
])
def test_check(w, minp, disc, rules):
    assert [h.rule for h in watch.check(w, minp, disc)] == rules


def test_describe():
    assert watch.describe("buy", 9 * G, 10 * G) == "laveste 9.00g ≤ 10.00g"
    assert watch.describe("discount", 0.25, 0.2) == "25 % under typisk pris (grense 20 %)"


def metrics(conn, house, item_id, minp, discount=None, ts=T0):
    conn.execute("INSERT OR REPLACE INTO item_metrics (house_id, item_id, computed_at, ts, minp, discount_mkt) "
                 "VALUES (?,?,?,?,?,?)", (house, item_id, ts, ts, minp, discount))


def setup(conn):
    conn.execute("INSERT INTO items (item_id, name, updated_at) VALUES (1, 'Black Lotus', 0)")
    conn.executemany("INSERT INTO houses VALUES (?, 'eu', 'B', 'normal', 'PvE', ?)", [(111, "alliance"), (117, "neutral")])
    return {"alliance": 111, "neutral": 117}


def test_alerts_respect_house_and_cooldown(conn):
    houses = setup(conn)
    watch.save(conn, 1, "alliance", buy_below=10 * G, sell_above=None, min_discount=None)
    metrics(conn, 111, 1, 9 * G)
    metrics(conn, 117, 1, 5 * G)  # cheaper on Blackwater, but the watch is for Alliance only
    new = watch.record_alerts(conn, houses, now=T0)
    assert [(a["faction"], a["hit"].rule) for a in new] == [("alliance", "buy")]
    assert watch.record_alerts(conn, houses, now=T0 + 3600) == []         # still true, within 24 h
    assert len(watch.record_alerts(conn, houses, now=T0 + 25 * 3600)) == 1  # raised again a day later
    assert watch.unseen_count(conn) == 2
    watch.mark_seen(conn)
    assert watch.unseen_count(conn) == 0
    assert watch.recent_alerts(conn)[0]["name"] == "Black Lotus"


def test_a_watch_for_every_house(conn):
    houses = setup(conn)
    watch.save(conn, 1, None, buy_below=10 * G, sell_above=None, min_discount=None)
    metrics(conn, 111, 1, 9 * G)
    metrics(conn, 117, 1, 8 * G)
    assert {a["faction"] for a in watch.record_alerts(conn, houses, now=T0)} == {"alliance", "neutral"}


def test_saving_again_replaces_and_remove_clears_alerts(conn):
    houses = setup(conn)
    watch.save(conn, 1, "alliance", 10 * G, None, None, "first")
    watch.save(conn, 1, "alliance", 12 * G, None, None, "second")
    ws = watch.watches(conn)
    assert len(ws) == 1 and ws[0].buy_below == 12 * G and ws[0].note == "second"
    metrics(conn, 111, 1, 9 * G)
    watch.record_alerts(conn, houses, now=T0)
    watch.remove(conn, ws[0].id)
    assert watch.watches(conn) == [] and watch.unseen_count(conn) == 0
    assert watch.watched_ids(conn) == set()
