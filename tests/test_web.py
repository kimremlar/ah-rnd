from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from ah.config import Config
from ah.web.app import create_app, gold
from tests.test_trading import seed


@pytest.fixture
def client(tmp_path):
    cfg = Config(factions=("alliance", "neutral"), database=tmp_path / "t.sqlite")
    from ah import db
    conn = db.connect(cfg.database)
    db.upsert_houses(conn, "eu", {"sets": [{"set": "B", "houses": {"alliance": 111, "neutral": 117}}]})
    seed(conn, 111, 1, typical_g=100, now_g=70)
    seed(conn, 117, 1, typical_g=150, now_g=150)
    conn.execute("INSERT INTO items (item_id, name, updated_at) VALUES (13468, 'Black Lotus', 0)")
    conn.commit()
    conn.close()
    return TestClient(create_app(cfg))


@pytest.mark.parametrize("copper, text", [
    (0, "0c"), (45, "45c"), (1234, "12s 34c"), (12345, "1g 23s"), (12_345_678, "1 234g 56s"), (-25_000, "-2g 50s"),
])
def test_gold_format(copper, text):
    assert gold(copper) == text


def test_trading_page_lists_the_candidate_with_credit_and_item_link(client):
    html = client.get("/trading").text
    assert "Item 1" in html
    assert 'href="https://umbralmarket.com/forever"' in html and "Data by Umbral Market" in html
    assert "https://umbralmarket.com/forever/item/1" in html


def test_cross_house_rows(client):
    html = client.get("/trading/rows", params={"mode": "cross", "buy": "alliance", "sell": "neutral"}).text
    assert "Blackwater" in html and "Item 1" in html


def test_bad_threshold_values_are_ignored(client):
    assert client.get("/trading/rows", params={"min_discount": "abc"}).status_code == 200


def test_unknown_house_is_refused(client):
    assert client.get("/trading", params={"buy": "horde"}).status_code == 400


def test_item_page_and_series(client):
    assert "Item 1" in client.get("/item/1").text
    series = client.get("/api/item/1/series").json()
    assert set(series) == {"alliance", "neutral"}
    assert len(series["alliance"]["daily"]) == 7 and len(series["alliance"]["hourly"]) == 1
    assert client.get("/item/999").status_code == 404


def test_phases_page_renders_with_credit(client):
    html = client.get("/phases").text
    assert "Markedsindeks" in html and "Data by Umbral Market" in html
    data = client.get("/api/market-index").json()
    assert set(data["houses"]) == {"alliance", "neutral"} and data["phases"]


def test_crafting_page_renders(client):
    resp = client.get("/crafting", params={"profession": "nonsense", "min_profit_gold": "x"})
    assert resp.status_code == 200 and "Data by Umbral Market" in resp.text


def test_watchlist_add_alert_view_and_remove(client):
    resp = client.post("/watchlist", data={"item_id": "1", "faction": "alliance", "buy_below": "80",
                                           "min_discount": "20", "note": "test"}, follow_redirects=False)
    assert resp.status_code == 303
    item_html = client.get("/item/1").text
    assert "kjøp under 80g 00s" in item_html
    html = client.get("/watchlist").text
    assert "Item 1" in html and "tag-buy" in html  # mkt 70g <= 80g holds right away
    assert "★" in client.get("/trading").text
    wid = html.split('/watchlist/')[1].split('/delete')[0]
    client.post(f"/watchlist/{wid}/delete")
    assert "Ingen items ennå" in client.get("/watchlist").text


def test_watchlist_rejects_bad_input_and_foreign_origin(client):
    assert client.post("/watchlist", data={"item_id": "999"}).status_code == 400
    assert client.post("/watchlist", data={"item_id": "1", "faction": "horde"}).status_code == 400
    resp = client.post("/alerts/seen", headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403


def test_watchlist_accepts_real_item_ids(client):
    resp = client.post("/watchlist", data={"item_id": "13468", "sell_above": "12,5"}, follow_redirects=False)
    assert resp.headers["location"] == "/item/13468?saved=1"
    assert "selg over 12g 50s" in client.get("/item/13468").text
    assert client.post("/watchlist", data={"item_id": "abc"}).status_code == 400
