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
