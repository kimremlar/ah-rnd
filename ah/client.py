"""Small client for the Umbral Market WoW: Forever API (https://umbralmarket.com/forever/developers).

House rules the client keeps: a User-Agent naming this app, gzip, a gentle pace between calls
to the same endpoint, and honouring 429 Retry-After. Whole-house endpoints (/items, /history)
are preferred over per-item calls.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable

import httpx

BASE_URL = "https://umbralmarket.com"
API = "/api/forever/v1"
CREDIT_TEXT = "Data by Umbral Market"
CREDIT_URL = "https://umbralmarket.com/forever"
ITEM_URL = "https://umbralmarket.com/forever/item/{id}"

# The /items row layout as of 2026-12. Rows are mapped by the "fields" list in each answer,
# so a reordering upstream does not silently shift columns.
ITEM_FIELDS = (
    "id", "bkey", "sfx", "name", "q", "icon", "cls", "sub", "ilvl", "req",
    "minp", "mkt", "med", "qty", "n", "chg24", "inv", "sold_per_day", "sale_rate", "avg_sale",
)


class ApiError(RuntimeError):
    pass


@dataclass
class ItemsSnapshot:
    house: int
    ts: int  # Blizzard's publish time of this scan
    scanned: int  # when Umbral read it
    rows: list[dict[str, Any]]


def rows_to_dicts(fields: list[str], rows: list[list[Any]]) -> list[dict[str, Any]]:
    missing = [f for f in ("id", "minp", "qty") if f not in fields]
    if missing:
        raise ApiError(f"/items answer lacks fields {missing}; got {fields}")
    return [dict(zip(fields, row)) for row in rows]


class UmbralClient:
    def __init__(
        self,
        user_agent: str,
        region: str = "eu",
        *,
        min_interval: float = 1.0,
        max_retries: int = 4,
        transport: httpx.BaseTransport | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.region = region
        self._min_interval = min_interval
        self._max_retries = max_retries
        self._sleep = sleep
        self._last_call: dict[str, float] = {}
        self._http = httpx.Client(
            base_url=BASE_URL,
            headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"},
            timeout=httpx.Timeout(60.0, connect=10.0),
            transport=transport,
        )

    def close(self) -> None:
        self._http.close()

    def __enter__(self) -> "UmbralClient":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # --- transport -------------------------------------------------------------------

    def _pace(self, endpoint: str) -> None:
        last = self._last_call.get(endpoint)
        if last is not None:
            wait = self._min_interval - (time.monotonic() - last)
            if wait > 0:
                self._sleep(wait)
        self._last_call[endpoint] = time.monotonic()

    def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        endpoint = path.removeprefix(API).strip("/").split("/")[0]
        for attempt in range(self._max_retries + 1):
            self._pace(endpoint)
            try:
                resp = self._http.get(path, params=params)
            except httpx.TransportError as exc:
                if attempt == self._max_retries:
                    raise ApiError(f"GET {path} failed: {exc}") from exc
                self._sleep(2 ** attempt)
                continue
            if resp.status_code == 200:
                return resp.json()
            if resp.status_code in (429, 500, 502, 503, 504) and attempt < self._max_retries:
                self._sleep(_retry_after(resp, attempt))
                continue
            raise ApiError(f"GET {path} -> HTTP {resp.status_code}: {resp.text[:200]}")
        raise ApiError(f"GET {path}: retries exhausted")

    # --- endpoints -------------------------------------------------------------------

    def houses(self) -> dict[str, Any]:
        return self._get(f"{API}/houses", {"region": self.region})

    def items(self, set_key: str, faction: str) -> ItemsSnapshot:
        data = self._get(f"{API}/items", {"region": self.region, "set": set_key, "faction": faction})
        return ItemsSnapshot(
            house=int(data["house"]),
            ts=int(data["ts"]),
            scanned=int(data.get("scanned") or data["ts"]),
            rows=rows_to_dicts(data["fields"], data["rows"]),
        )

    def house_history(self, house: int) -> dict[str, Any]:
        """Daily history of every plain item in one house (up to 90 days)."""
        return self._get(f"{API}/history", {"region": self.region, "house": house})

    def item_history(self, item_id: int, house: int, period: str = "7d", bkey: str = "") -> dict[str, Any]:
        params = {"region": self.region, "house": house, "period": period}
        if bkey:
            params["bkey"] = bkey
        return self._get(f"{API}/history/{int(item_id)}", params)

    def recipes(self) -> dict[str, Any]:
        return self._get(f"{API}/recipes")

    def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        return self._get(f"{API}/search", {"q": query, "limit": limit}).get("items", [])


def _retry_after(resp: httpx.Response, attempt: int) -> float:
    header = resp.headers.get("Retry-After")
    try:
        return max(1.0, float(header)) if header else float(2 ** (attempt + 1))
    except ValueError:
        return float(2 ** (attempt + 1))
