from __future__ import annotations

import math
import textwrap

import pytest

from ah import db, phases

D = phases.DAY
T0 = 1_797_465_600  # 2026-12-17


# --- index ------------------------------------------------------------------------------


def test_chained_index_follows_the_median_item():
    # three items: one doubles, two fall 10 % -> the median move is -10 %
    prices = {1: {0: 100, D: 200}, 2: {0: 100, D: 90}, 3: {0: 50, D: 45}}
    idx = phases.chained_index(prices, min_items=1)
    assert idx[0] == (0, 1.0)
    assert idx[1][1] == pytest.approx(0.9)


def test_chained_index_is_not_moved_by_items_entering_or_leaving():
    # item 2 only exists on day 1 at a huge price: no change for it, so it cannot move the index
    prices = {1: {0: 100, D: 100, 2 * D: 110}, 2: {D: 99999}}
    idx = phases.chained_index(prices, min_items=1)
    assert [round(v, 3) for _, v in idx] == [1.0, 1.0, 1.1]


def test_chained_index_holds_level_on_thin_days():
    prices = {1: {0: 100, D: 50}}
    assert phases.chained_index(prices, min_items=5)[1][1] == 1.0


def test_daily_rate_and_holding_cost():
    idx = [(i * D, 0.95 ** i) for i in range(8)]
    assert phases.daily_rate(idx, 7) == pytest.approx(-0.05)
    assert phases.holding_cost(-0.05, 10) == pytest.approx(0.95 ** 10 - 1)
    assert phases.holding_cost(None, 10) is None


def test_window_change_needs_data_for_the_whole_window():
    idx = [(0, 1.0), (D, 1.2), (2 * D, 1.5)]
    assert phases.window_change(idx, 0, 2 * D) == pytest.approx(0.5)
    assert phases.window_change(idx, -D, D) is None  # starts before the data
    assert phases.window_change(idx, D, 5 * D) is None  # ends after it


# --- calendar ---------------------------------------------------------------------------


def write(tmp_path, text):
    p = tmp_path / "phases.yaml"
    p.write_text(textwrap.dedent(text))
    return p


def test_calendar_loads_sorted_and_reports_bad_entries(tmp_path):
    path = write(tmp_path, """
        phases:
          - {name: Later, date: 2027-02-01, categories: [flask]}
          - {name: Early, date: 2026-12-15, end: 2027-01-02, kind: event}
          - {name: Broken, date: not-a-date}
          - {name: Bad category, date: 2027-01-01, categories: [unicorns]}
    """)
    cal = phases.load_calendar(path)
    assert [p.name for p in cal.phases] == ["Early", "Later"]
    assert cal.phases[0].end_date.isoformat() == "2027-01-02"
    assert len(cal.errors) == 2 and "unicorns" in cal.errors[1]


def test_missing_or_invalid_file_is_an_error_not_a_crash(tmp_path):
    assert phases.load_calendar(tmp_path / "nope.yaml").errors
    assert phases.load_calendar(write(tmp_path, "phases: [unclosed")).errors


def test_items_resolve_by_name_or_id(conn, tmp_path):
    db.store_live_snapshot(conn, 111, T0, T0, [
        {"id": 13510, "name": "Flask of the Titans", "minp": 1, "qty": 1, "cls": 0, "sub": 3},
        {"id": 7078, "name": "Essence of Fire", "minp": 1, "qty": 1, "cls": 7, "sub": 10},
    ], now=T0)
    cal = phases.load_calendar(write(tmp_path, """
        phases:
          - {name: P, date: 2027-01-01, items: [flask of the titans, 7078, Nonexistent Thing], categories: [elemental]}
    """))
    phases.resolve_items(conn, cal)
    p = cal.phases[0]
    assert p.item_ids == [13510, 7078]
    assert p.unresolved == ["Nonexistent Thing"]
    assert phases.phase_items(conn, p) == [7078, 13510]


# --- event study --------------------------------------------------------------------------


def test_event_study_measures_against_the_market(conn):
    items = [{"id": i, "name": f"Item {i}", "minp": 1, "qty": 1, "cls": 7, "sub": 9} for i in range(1, 7)]
    items.append({"id": 99, "name": "Holly", "minp": 1, "qty": 1, "cls": 15, "sub": 3})
    db.store_live_snapshot(conn, 111, T0, T0, items, now=T0)
    conn.executemany("INSERT INTO tsm_stats VALUES (?, 10, 0.5, 1, 0)", [(i,) for i in range(1, 7)])
    days = [T0 - 14 * D + i * D for i in range(15)]
    market = {str(i): [[0, 1000 * 0.98 ** k, 0, 1] for k in range(15)] for i in range(1, 7)}  # -2 %/day
    holly = [None] * 7 + [[0, 500 * 0.9 ** k, 0, 1] for k in range(8)]  # appears at the start, -10 %/day
    db.store_backfill(conn, {"house": 111, "ts": T0, "days": days, "fields": ["minp", "mkt", "med", "qty"],
                             "items": {**market, "99": holly}}, now=T0)
    phase = phases.Phase(name="Veil", start=days[7], categories=["holiday"], item_ids=[99])
    rows = {r["label"]: r for r in phases.event_study(conn, 111, phase)}
    holly_row = rows["Holly"]
    assert holly_row["-7d → 0"] is None  # did not exist before the start
    assert holly_row["0 → +7d"] == pytest.approx(0.9 ** 7 - 1)
    assert holly_row["0 → +7d ex"] == pytest.approx(0.9 ** 7 / 0.98 ** 7 - 1)
    assert phases.daily_rate(phases.market_index(conn, 111)) == pytest.approx(-0.02)
    assert math.isclose(rows["kategori: holiday"]["0 → i dag"], 0.9 ** 7 - 1)
