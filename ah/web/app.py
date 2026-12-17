"""Local web UI. Run with `ah serve` and open http://127.0.0.1:8050.

Every page that shows prices carries the "Data by Umbral Market" link (base.html footer), and item
names link to the item's Umbral page, as the API's terms ask.
"""

from __future__ import annotations

import dataclasses
import sqlite3
import time
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from urllib.parse import urlparse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import crafting, db, phases, trading, watch
from ..client import CREDIT_TEXT, CREDIT_URL, ITEM_URL
from ..config import Config, CraftSettings, TradingSettings, load_config

HERE = Path(__file__).parent
FACTION_LABEL = {"alliance": "Alliance", "horde": "Horde", "neutral": "Blackwater"}
QUALITY_CLASS = {0: "q0", 1: "q1", 2: "q2", 3: "q3", 4: "q4", 5: "q5"}


# --- formatting -------------------------------------------------------------------------


def gold(copper: float | None) -> str:
    """12345 -> '1g 23s 45c', compact: drops leading zero units."""
    if copper is None:
        return "–"
    sign = "-" if copper < 0 else ""
    c = int(round(abs(copper)))
    g, s, cc = c // 10_000, (c // 100) % 100, c % 100
    if g:
        return f"{sign}{g:,}g {s:02d}s".replace(",", " ")
    if s:
        return f"{sign}{s}s {cc:02d}c"
    return f"{sign}{cc}c"


def pct(x: float | None, signed: bool = False) -> str:
    if x is None:
        return "–"
    return f"{x * 100:+.0f} %" if signed else f"{x * 100:.0f} %"


def num(x: float | None, digits: int = 1) -> str:
    return "–" if x is None else f"{x:,.{digits}f}".replace(",", " ")


# --- app --------------------------------------------------------------------------------


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load_config()
    app = FastAPI(title="ah-rnd", docs_url=None, redoc_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters.update(gold=gold, pct=pct, num=num)
    templates.env.globals.update(
        credit_text=CREDIT_TEXT, credit_url=CREDIT_URL, item_url=ITEM_URL,
        faction_label=FACTION_LABEL, quality_class=QUALITY_CLASS,
    )

    def conn() -> sqlite3.Connection:
        return db.connect(cfg.database)

    def houses(c: sqlite3.Connection) -> dict[str, int]:
        found = {f: db.house_id(c, cfg.region, cfg.set_key, f) for f in cfg.factions}
        return {f: h for f, h in found.items() if h is not None}

    def page(request: Request, name: str, **ctx: Any) -> HTMLResponse:
        c = conn()
        base = {"cfg": cfg, "unseen_alerts": watch.unseen_count(c), "watched": watch.watched_ids(c)}
        return templates.TemplateResponse(request, name, {**base, **ctx})

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        """The UI only listens on localhost, but a web page in the same browser could still POST to it.
        Refuse a state change whose Origin or Referer is another site."""
        if request.method == "POST" and not _same_origin(request):
            return HTMLResponse("Forespørsel fra en annen side avvist.", status_code=403)
        return await call_next(request)

    @app.get("/")
    def index() -> RedirectResponse:
        return RedirectResponse("/trading")

    @app.get("/trading", response_class=HTMLResponse)
    def trading_page(request: Request) -> HTMLResponse:
        return page(request, "trading.html", **_trading_context(request, cfg, conn(), houses))

    @app.get("/trading/rows", response_class=HTMLResponse)
    def trading_rows(request: Request) -> HTMLResponse:
        return page(request, "_trading_rows.html", oob=True, **_trading_context(request, cfg, conn(), houses))

    @app.get("/phases", response_class=HTMLResponse)
    def phases_page(request: Request) -> HTMLResponse:
        return page(request, "phases.html", **_phases_context(request, conn(), houses))

    @app.get("/api/market-index")
    def market_index_api() -> JSONResponse:
        c = conn()
        cal = phases.load_calendar()
        return JSONResponse({
            "houses": {f: phases.market_index(c, h) for f, h in houses(c).items()},
            "phases": [{"name": p.name, "start": p.start, "end": p.end, "kind": p.kind} for p in cal.phases],
        })

    @app.get("/crafting", response_class=HTMLResponse)
    def crafting_page(request: Request) -> HTMLResponse:
        return page(request, "crafting.html", **_crafting_context(request, cfg, conn(), houses))

    @app.get("/watchlist", response_class=HTMLResponse)
    def watchlist_page(request: Request) -> HTMLResponse:
        c = conn()
        rows = watch.current(c, houses(c))
        names = {r[0]: (r[1], r[2]) for r in c.execute("SELECT item_id, name, quality FROM items")}
        return page(request, "watchlist.html", rows=rows, names=names, alerts=watch.recent_alerts(c),
                    describe=watch.describe, rule_label=watch.RULE_LABEL)

    @app.post("/watchlist")
    async def watchlist_save(request: Request) -> RedirectResponse:
        form = await request.form()
        c = conn()
        item_id = _item_id(form.get("item_id"))
        if c.execute("SELECT 1 FROM items WHERE item_id=?", (item_id,)).fetchone() is None:
            raise HTTPException(400, "unknown item")
        faction = form.get("faction") or None
        if faction is not None and faction not in houses(c):
            raise HTTPException(400, "unknown house")
        watch.save(c, item_id, faction, _gold_field(form.get("buy_below")), _gold_field(form.get("sell_above")),
                   _pct_field(form.get("min_discount")), str(form.get("note") or "")[:200])
        return RedirectResponse(f"/item/{item_id}?saved=1", status_code=303)

    @app.post("/watchlist/{watch_id}/delete")
    def watchlist_delete(watch_id: int) -> RedirectResponse:
        watch.remove(conn(), watch_id)
        return RedirectResponse("/watchlist", status_code=303)

    @app.post("/alerts/seen")
    def alerts_seen() -> RedirectResponse:
        watch.mark_seen(conn())
        return RedirectResponse("/watchlist", status_code=303)

    @app.get("/item/{item_id}", response_class=HTMLResponse)
    def item_page(request: Request, item_id: int) -> HTMLResponse:
        c = conn()
        item = c.execute("SELECT * FROM items WHERE item_id=?", (item_id,)).fetchone()
        if item is None:
            raise HTTPException(404, "unknown item")
        metrics = {
            f: c.execute("SELECT * FROM item_metrics WHERE house_id=? AND item_id=?", (h, item_id)).fetchone()
            for f, h in houses(c).items()
        }
        item_watches = [w for w in watch.watches(c) if w.item_id == item_id]
        return page(request, "item.html", item=item, metrics=metrics, item_watches=item_watches,
                    saved=request.query_params.get("saved") == "1")

    @app.get("/api/item/{item_id}/series")
    def item_series(item_id: int) -> JSONResponse:
        c = conn()
        return JSONResponse({f: _series(c, h, item_id) for f, h in houses(c).items()})

    return app


# --- phase view -------------------------------------------------------------------------


def _phases_context(request: Request, c: sqlite3.Connection, houses_fn) -> dict[str, Any]:
    hs = houses_fn(c)
    house = request.query_params.get("house") or next(iter(hs), "alliance")
    if house not in hs:
        raise HTTPException(400, "unknown house")
    cal = phases.load_calendar()
    phases.resolve_items(c, cal)
    now = int(time.time())
    past = [p for p in cal.phases if p.is_past(now)]
    upcoming = [p for p in cal.phases if not p.is_past(now)]
    selected = _pick(cal.phases, request.query_params.get("phase"), past[-1] if past else None)
    target = _pick(cal.phases, request.query_params.get("next"), upcoming[0] if upcoming else None)
    market = phases.market_index(c, hs[house])
    rate = phases.daily_rate(market)
    days_to = (target.start - now) / phases.DAY if target else None
    return {
        "houses": hs, "house": house, "cal": cal, "now": now,
        "selected": selected, "target": target,
        "study": phases.event_study(c, hs[house], selected) if selected else [],
        "windows": [w[0] for w in phases.WINDOWS],
        "cands": phases.candidates(c, hs[house], target, now) if target else [],
        "market_rate": rate, "market_total": market[-1][1] - 1 if market else None,
        "days_to": days_to, "holding": phases.holding_cost(rate, days_to or 0),
        "category_names": list(phases.CATEGORIES),
    }


def _pick(items: list, raw: str | None, default):
    try:
        return items[int(raw)] if raw not in (None, "") else default
    except (ValueError, IndexError):
        return default


# --- craft view -------------------------------------------------------------------------


def _crafting_context(request: Request, cfg: Config, c: sqlite3.Connection, houses_fn) -> dict[str, Any]:
    hs = houses_fn(c)
    house = request.query_params.get("house") or next(iter(hs), "alliance")
    if house not in hs:
        raise HTTPException(400, "unknown house")
    profs = crafting.professions(c)
    profession = request.query_params.get("profession") or None
    if profession not in profs:
        profession = None
    settings = _numeric_overrides(request, cfg.crafting, ("min_profit_gold", "min_liquidity", "market_share"))
    incomplete = request.query_params.get("incomplete") == "1"
    results, unknown_vendor = crafting.analyse(c, hs[house], cfg.rules_for(house), settings, profession, incomplete)
    limit = _int(request.query_params.get("limit"), 150)
    return {
        "houses": hs, "house": house, "profs": profs, "profession": profession, "settings": settings,
        "incomplete": incomplete, "rows": results[:limit], "total": len(results), "rules": cfg.rules_for(house),
        "unknown_vendor": unknown_vendor,
    }


def _numeric_overrides(request: Request, base, names: tuple[str, ...]):
    overrides = {}
    for name in names:
        try:
            raw = request.query_params.get(name)
            if raw not in (None, ""):
                overrides[name] = float(raw)
        except ValueError:
            continue
    return dataclasses.replace(base, **overrides)


# --- trading view -----------------------------------------------------------------------


def _settings_from_query(request: Request, base: TradingSettings) -> TradingSettings:
    """Override any TradingSettings field given as a query parameter; ignore bad values."""
    overrides = {}
    for f in dataclasses.fields(TradingSettings):
        raw = request.query_params.get(f.name)
        if raw in (None, ""):
            continue
        try:
            overrides[f.name] = float(raw)
        except ValueError:
            continue
    return dataclasses.replace(base, **overrides)


def _trading_context(request: Request, cfg: Config, c: sqlite3.Connection, houses_fn) -> dict[str, Any]:
    hs = houses_fn(c)
    mode = request.query_params.get("mode", "flip")
    buy = request.query_params.get("buy") or next(iter(hs), "alliance")
    sell = request.query_params.get("sell") or buy
    if buy not in hs or sell not in hs:
        raise HTTPException(400, "unknown house")
    if mode == "cross" and sell == buy:
        sell = _other(buy, hs)
    settings = _settings_from_query(request, cfg.trading)
    limit = _int(request.query_params.get("limit"), 100)
    if mode == "cross" and buy != sell:
        rows = trading.cross_house(c, hs[buy], hs[sell], cfg.rules_for(sell), settings)
    else:
        mode, sell = "flip", buy
        rows = trading.flips(c, hs[buy], cfg.rules_for(buy), settings)
    return {
        "mode": mode, "buy": buy, "sell": sell, "houses": hs, "settings": settings,
        "rows": rows[:limit], "total": len(rows), "limit": limit,
        "rules": cfg.rules_for(sell), "scan_ts": _scan_ts(c, hs[buy]),
    }


def _same_origin(request: Request) -> bool:
    source = request.headers.get("origin") or request.headers.get("referer")
    if not source:
        return True  # a plain form post from a browser always sends one of them; tools may not
    return urlparse(source).netloc == request.headers.get("host")


def _item_id(raw: Any) -> int:
    try:
        return int(str(raw))
    except ValueError:
        raise HTTPException(400, "bad item id") from None


def _gold_field(raw: Any) -> int | None:
    """Gold typed in a form ("12.5" or "12,5") to copper; empty or invalid = rule off."""
    try:
        value = float(str(raw).replace(",", ".")) if raw not in (None, "") else None
    except ValueError:
        return None
    return int(round(value * 10_000)) if value is not None and value >= 0 else None


def _pct_field(raw: Any) -> float | None:
    """Percent typed in a form ("20") to a fraction; empty or invalid = rule off."""
    try:
        value = float(str(raw).replace(",", ".")) if raw not in (None, "") else None
    except ValueError:
        return None
    return value / 100 if value is not None and 0 < value < 100 else None


def _other(faction: str, hs: dict[str, int]) -> str:
    return next((f for f in hs if f != faction), faction)


def _int(raw: str | None, default: int) -> int:
    try:
        return max(1, min(1000, int(raw))) if raw else default
    except ValueError:
        return default


def _scan_ts(c: sqlite3.Connection, house: int) -> int | None:
    return c.execute("SELECT MAX(ts) FROM item_metrics WHERE house_id=?", (house,)).fetchone()[0]


def _series(c: sqlite3.Connection, house: int, item_id: int) -> dict[str, list]:
    daily = c.execute(
        "SELECT day, minp, mkt, qty FROM prices_daily WHERE house_id=? AND item_id=? ORDER BY day",
        (house, item_id),
    ).fetchall()
    hourly = c.execute(
        "SELECT ts, minp, mkt, qty FROM prices_hourly WHERE house_id=? AND item_id=? ORDER BY ts",
        (house, item_id),
    ).fetchall()
    return {"daily": [list(r) for r in daily], "hourly": [list(r) for r in hourly]}
