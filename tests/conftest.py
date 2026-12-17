from __future__ import annotations

import pytest

from ah import db

FIELDS = ["id", "bkey", "sfx", "name", "q", "icon", "cls", "sub", "ilvl", "req",
          "minp", "mkt", "med", "qty", "n", "chg24", "inv", "sold_per_day", "sale_rate", "avg_sale"]


def item_row(item_id: int, minp: int, qty: int = 10, *, bkey: str = "", name: str | None = None,
             sold_per_day: float | None = 5.0) -> dict:
    return {
        "id": item_id, "bkey": bkey, "sfx": "of the Bear" if bkey else "", "name": name or f"Item {item_id}",
        "q": 1, "icon": "inv_x", "cls": 7, "sub": 0, "ilvl": 10, "req": 0,
        "minp": minp, "mkt": minp + 100, "med": minp + 200, "qty": qty, "n": max(1, qty // 2),
        "chg24": 0.0, "inv": 0, "sold_per_day": sold_per_day, "sale_rate": 0.5, "avg_sale": minp,
    }


def as_array(row: dict) -> list:
    return [row[f] for f in FIELDS]


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()
