"""Command line: `ah collect`, `ah backfill`, `ah status`, `ah houses`."""

from __future__ import annotations

import argparse
import logging
import sys
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler

from . import analysis, collector, db, phases
from .client import UmbralClient
from .config import ROOT, load_config


def _setup_logging(verbose: bool) -> None:
    (ROOT / "logs").mkdir(exist_ok=True)
    handlers: list[logging.Handler] = [
        RotatingFileHandler(ROOT / "logs" / "collector.log", maxBytes=2_000_000, backupCount=3),
        logging.StreamHandler(sys.stderr),
    ]
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=handlers,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _fmt(ts: int | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def cmd_collect(args: argparse.Namespace) -> int:
    cfg = load_config()
    conn = db.connect(cfg.database)
    with UmbralClient(cfg.user_agent, cfg.region) as client:
        # A first run with an empty database fills history first.
        if conn.execute("SELECT COUNT(*) FROM prices_daily").fetchone()[0] == 0:
            collector.backfill(conn, client, cfg)
        results = collector.collect(conn, client, cfg)
    for r in results:
        print(f"{r.faction:9} house={r.house} {r.status:9} rows={r.rows} scan={_fmt(r.ts)}"
              + (f" error={r.error}" if r.error else ""))
    return 1 if any(r.status == "error" for r in results) else 0


def cmd_backfill(args: argparse.Namespace) -> int:
    cfg = load_config()
    conn = db.connect(cfg.database)
    with UmbralClient(cfg.user_agent, cfg.region) as client:
        counts = collector.backfill(conn, client, cfg)
    for key, value in counts.items():
        print(f"{key:9} {value}")
    return 0


def cmd_backfill_hourly(args: argparse.Namespace) -> int:
    """7 days of hourly history for the items that matter most (see phases.hourly_selection)."""
    cfg = load_config()
    conn = db.connect(cfg.database)
    cal = phases.load_calendar()
    phases.resolve_items(conn, cal)
    now = int(time.time())
    with UmbralClient(cfg.user_agent, cfg.region) as client:
        houses = collector.ensure_houses(conn, client, cfg)
        selection = {f: phases.hourly_selection(conn, h, cal, now, args.per_house) for f, h in houses.items()}
        total = sum(len(v) for v in selection.values())
        print(f"fetching hourly history for {total} item/house pairs (about {total // 60 + 1} min)")

        def progress(faction: str, i: int, n: int) -> None:
            if i % 25 == 0 or i == n:
                print(f"  {faction}: {i}/{n}", flush=True)

        added = collector.backfill_hourly(conn, client, cfg, selection, progress)
    for faction, rows in added.items():
        print(f"{faction:9} hourly rows added={rows}")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config()
    conn = db.connect(cfg.database)
    print(f"database: {cfg.database}")
    for h in conn.execute("SELECT * FROM houses WHERE set_key=? AND region=?", (cfg.set_key, cfg.region)):
        if h["faction"] not in cfg.factions:
            continue
        last = conn.execute(
            "SELECT MAX(ts) t, COUNT(*) c FROM snapshots WHERE house_id=? AND source='live'",
            (h["house_id"],),
        ).fetchone()
        daily = conn.execute(
            "SELECT MIN(day) a, MAX(day) b FROM prices_daily WHERE house_id=?", (h["house_id"],)
        ).fetchone()
        age = f"{(time.time() - last['t']) / 3600:.1f} h ago" if last["t"] else "never"
        print(f"{h['faction']:9} house={h['house_id']} live scans={last['c']} last={_fmt(last['t'])} ({age})"
              f" daily {_fmt(daily['a'])[:10]} .. {_fmt(daily['b'])[:10]}")
    for table in ("items", "prices_hourly", "prices_daily", "variants_latest", "recipes"):
        print(f"{table:16} {conn.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]:>10,}")
    return 0


def _gold(copper: float | None) -> str:
    return "-" if copper is None else f"{copper / 10000:,.2f}g"


def _pct(x: float | None) -> str:
    return "-" if x is None else f"{x * 100:+.0f}%"


def cmd_metrics(args: argparse.Namespace) -> int:
    cfg = load_config()
    conn = db.connect(cfg.database)
    for faction in cfg.factions:
        house = db.house_id(conn, cfg.region, cfg.set_key, faction)
        if house is not None:
            print(f"{faction:9} house={house} items={analysis.compute_house(conn, house, cfg.analysis)}")
    return 0


def cmd_top(args: argparse.Namespace) -> int:
    """Quick look in the terminal: liquid items furthest below their typical price."""
    cfg = load_config()
    conn = db.connect(cfg.database)
    house = db.house_id(conn, cfg.region, cfg.set_key, args.faction)
    rows = conn.execute(
        "SELECT i.name, m.* FROM item_metrics m JOIN items i USING (item_id) "
        "WHERE m.house_id=? AND m.discount_mkt IS NOT NULL AND m.liquidity >= ? AND m.typical_price >= ? "
        "ORDER BY m.discount_mkt DESC LIMIT ?",
        (house, args.min_liquidity, args.min_gold * 10000, args.limit),
    ).fetchall()
    print(f"{'item':32} {'now':>11} {'typical':>11} {'mkt':>11} {'disc':>5} {'dmkt':>5} {'cv14':>5} {'sold/d':>7} {'liq':>4}")
    for r in rows:
        sold = r["tsm_sold_per_day"] if r["tsm_sold_per_day"] is not None else r["est_sold_per_day"]
        print(f"{r['name'][:32]:32} {_gold(r['minp']):>11} {_gold(r['typical_price']):>11} "
              f"{_gold(r['mkt']):>11} {_pct(-r['discount']):>5} {_pct(-r['discount_mkt']):>5} {'-' if r['cv_14d'] is None else f"{r['cv_14d']:.2f}":>5} {(sold or 0):7.1f} {r['liquidity']:4.2f}")
    print("Data by Umbral Market - https://umbralmarket.com/forever")
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from .web.app import create_app

    print(f"AH R&D on http://{args.host}:{args.port}")
    uvicorn.run(create_app(), host=args.host, port=args.port, log_level="warning")
    return 0


def cmd_houses(args: argparse.Namespace) -> int:
    cfg = load_config()
    with UmbralClient(cfg.user_agent, cfg.region) as client:
        answer = client.houses()
    for s in answer.get("sets", []):
        houses = ", ".join(f"{f}={hid}" for f, hid in (s.get("houses") or {}).items())
        print(f"set {s['set']}  {s.get('label') or '-':14} {houses}{'  (empty)' if s.get('empty') else ''}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ah", description="WoW: Forever auction-house analysis")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("collect", help="store the latest scan of each configured house (run hourly)")
    sub.add_parser("backfill", help="load daily history and recipes from Umbral")
    sub.add_parser("status", help="show what is stored")
    bh = sub.add_parser("backfill-hourly", help="7 days of hourly history for selected items (one call per item)")
    bh.add_argument("--per-house", type=int, default=150, help="items per house (default 150)")
    sub.add_parser("houses", help="list realm types and house ids")
    serve = sub.add_parser("serve", help="start the local web UI")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8050)
    sub.add_parser("metrics", help="recompute derived measures from stored prices")
    top = sub.add_parser("top", help="liquid items furthest below their typical price")
    top.add_argument("--faction", default="alliance")
    top.add_argument("--limit", type=int, default=25)
    top.add_argument("--min-liquidity", type=float, default=0.3)
    top.add_argument("--min-gold", type=float, default=1.0, help="ignore items typically worth less")
    args = parser.parse_args(argv)
    _setup_logging(args.verbose)
    handler = {"collect": cmd_collect, "backfill": cmd_backfill, "status": cmd_status, "houses": cmd_houses,
               "metrics": cmd_metrics, "backfill-hourly": cmd_backfill_hourly, "top": cmd_top, "serve": cmd_serve}
    return handler[args.command](args)


if __name__ == "__main__":
    sys.exit(main())
