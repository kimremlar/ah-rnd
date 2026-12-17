from __future__ import annotations

import time

from ah import collector
from ah.client import ApiError, ItemsSnapshot
from ah.config import Config
from tests.conftest import item_row

HOUSES = {"sets": [{"set": "B", "ruleset": "normal", "label": "PvE",
                    "houses": {"alliance": 111, "horde": 114, "neutral": 117}}]}


class FakeClient:
    def __init__(self, scans, failing=()):
        self.scans = scans  # faction -> list of (ts, rows), served in order
        self.failing = set(failing)
        self.calls = []

    def houses(self):
        self.calls.append("houses")
        return HOUSES

    def items(self, set_key, faction):
        self.calls.append(f"items:{faction}")
        if faction in self.failing:
            raise ApiError("boom")
        ts, rows = self.scans[faction].pop(0) if len(self.scans[faction]) > 1 else self.scans[faction][0]
        house = {"alliance": 111, "neutral": 117}[faction]
        return ItemsSnapshot(house=house, ts=ts, scanned=ts, rows=rows)


CFG = Config(factions=("alliance", "neutral"))
NOW = int(time.time()) // 3600 * 3600  # a recent scan, so retention keeps it


def test_collect_stores_each_house_and_skips_an_unchanged_scan(conn):
    client = FakeClient({"alliance": [(NOW, [item_row(1, 500)])], "neutral": [(NOW, [item_row(1, 900)])]})
    first = collector.collect(conn, client, CFG)
    second = collector.collect(conn, client, CFG)
    assert [r.status for r in first] == ["stored", "stored"]
    assert [r.status for r in second] == ["unchanged", "unchanged"]
    assert client.calls.count("houses") == 1  # house ids are cached in the database
    assert conn.execute("SELECT COUNT(*) FROM prices_hourly").fetchone()[0] == 2


def test_one_failing_house_does_not_stop_the_other(conn):
    client = FakeClient({"neutral": [(NOW, [item_row(1, 900)])]}, failing={"alliance"})
    results = {r.faction: r for r in collector.collect(conn, client, CFG)}
    assert results["alliance"].status == "error"
    assert results["neutral"].status == "stored"


def test_collect_raises_watchlist_alerts(conn):
    from ah import watch
    client = FakeClient({"alliance": [(NOW, [item_row(1, 500)])], "neutral": [(NOW, [item_row(1, 900)])]})
    collector.ensure_houses(conn, client, CFG)
    conn.execute("INSERT INTO items (item_id, name, updated_at) VALUES (1, 'Item 1', 0)")
    watch.save(conn, 1, None, buy_below=600, sell_above=None, min_discount=None)
    collector.collect(conn, client, CFG)
    alerts = watch.recent_alerts(conn)
    assert [(a["faction"], a["rule"]) for a in alerts] == [("alliance", "buy")]
