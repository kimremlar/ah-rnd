from __future__ import annotations

import httpx
import pytest

from ah.client import ApiError, UmbralClient, rows_to_dicts
from tests.conftest import FIELDS, as_array, item_row


def make_client(handler, sleeps=None):
    return UmbralClient(
        "ah-rnd-test/1.0", "eu", min_interval=0, transport=httpx.MockTransport(handler),
        sleep=(sleeps.append if sleeps is not None else (lambda s: None)),
    )


def items_answer(rows):
    return {"house": 111, "ts": 1000, "scanned": 1100, "fields": FIELDS, "rows": [as_array(r) for r in rows]}


def test_items_maps_rows_by_field_names_and_sends_user_agent():
    seen = {}

    def handler(request: httpx.Request):
        seen["ua"] = request.headers["User-Agent"]
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json=items_answer([item_row(12360, 276996)]))

    snap = make_client(handler).items("B", "alliance")
    assert seen["ua"] == "ah-rnd-test/1.0"
    assert seen["params"] == {"region": "eu", "set": "B", "faction": "alliance"}
    assert (snap.house, snap.ts, snap.scanned) == (111, 1000, 1100)
    assert snap.rows[0]["id"] == 12360 and snap.rows[0]["minp"] == 276996


def test_rows_follow_the_field_list_not_a_fixed_order():
    rows = rows_to_dicts(["qty", "minp", "id"], [[3, 500, 7]])
    assert rows == [{"qty": 3, "minp": 500, "id": 7}]


def test_rows_without_required_fields_are_refused():
    with pytest.raises(ApiError):
        rows_to_dicts(["id", "name"], [[1, "x"]])


def test_429_waits_retry_after_then_succeeds():
    calls, sleeps = [], []

    def handler(request):
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"sets": []})

    assert make_client(handler, sleeps).houses() == {"sets": []}
    assert len(calls) == 2 and sleeps == [7.0]


def test_client_error_is_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(404, text="nope")

    with pytest.raises(ApiError, match="404"):
        make_client(handler).houses()
    assert len(calls) == 1


def test_persistent_5xx_gives_up():
    def handler(request):
        return httpx.Response(503)

    with pytest.raises(ApiError):
        make_client(handler).houses()
