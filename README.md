# ah-rnd

A personal analysis app for the auction houses of **WoW: Forever** (EU, PvE): the Alliance house
(111) and Blackwater (117). It collects prices every hour and looks for patterns for two strategies:
buying ahead of a new content phase, and short-term flipping.

Prices are from **[Data by Umbral Market](https://umbralmarket.com/forever)**. The API is free on the
condition that every page showing its prices carries that link, and that the data is not resold or
republished as a price feed. This app runs locally and keeps the data local.

## Status

| Step | What | Status |
|---|---|---|
| 0 | Map the API | done |
| 1 | API client + collector | done |
| 2 | Storage (SQLite) | done |
| 3 | Calculations (median, volatility, moving averages, turnover, profit after cut) | done |
| 4 | Trading screen (incl. cross-house gaps) | done |
| 5 | Phase screen + phase calendar | next |
| 6 | Craft analysis | |
| 7 | Watchlist + highlights | |

## Setup

Python 3.12 or newer.

```sh
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/ah collect        # first run also backfills daily history and recipes
.venv/bin/ah status
.venv/bin/pytest
```

Settings are in `config.yaml` (house, factions, AH cut per house, retention). Put personal overrides
in `config.local.yaml`, which git ignores.

## Running the collector every hour

`ah collect` makes **one `/items` call per house** and stores the scan. Blizzard publishes each house
about once an hour; calling more often returns the same scan, which the collector recognises by its
publish time and skips. That keeps us inside Umbral's "one request per house per hour" ask.

### macOS (launchd, recommended)

```sh
scripts/install-launchd.sh      # runs at minute 10 of every hour, and once right away
scripts/uninstall-launchd.sh    # to stop it
```

launchd runs a job it missed while the Mac slept as soon as it wakes, so a closed lid gives a gap in
the hourly data, not an error. The daily history fills those days from Umbral on the next backfill
(`ah backfill`). Logs: `logs/collector.log` (rotated), plus `logs/launchd.*.log`.

Check that it runs:

```sh
launchctl print gui/$(id -u)/no.ahrnd.collector | grep -E 'state|last exit'
tail -f logs/collector.log
```

### cron (alternative, also Linux / Raspberry Pi)

```sh
crontab -e
# add:
10 * * * * cd /path/to/ah-rnd && .venv/bin/ah collect >> logs/cron.log 2>&1
```

On macOS cron does not catch up after sleep; launchd does.

## Commands

| Command | Does |
|---|---|
| `ah collect` | Stores the latest scan of each configured house (run hourly) |
| `ah backfill` | Reloads Umbral's daily history (up to 90 days) and the recipe list |
| `ah status` | What is stored, and when the last scan was |
| `ah houses` | Realm types and house ids, to pick `set` and `factions` |
| `ah serve` | Starts the web UI on http://127.0.0.1:8050 |
| `ah metrics` | Recomputes the derived measures (also done after every stored scan) |
| `ah top [--faction neutral] [--min-gold 1]` | Quick terminal list of liquid items furthest under their typical price |

## Derived measures

`item_metrics` holds one row per item and house, rebuilt after every stored scan
(`ah/analysis.py`, using the pure functions in `ah/metrics.py`, which `tests/test_metrics.py` covers).

| Measure | How |
|---|---|
| `typical_price` | Median of the daily market value over the last 7 full days. The median ignores a single spike day |
| `discount` | `1 - minp / typical_price`. One cheap unit is enough to move it |
| `discount_mkt` | `1 - mkt / typical_price`, where `mkt` is the average of the cheapest 15 % of units: harder for a single listing to fake, so screens sort on it |
| `ma_24h`, `ma_7d` | Mean market value over the last 24 h of scans / the last 7 full days |
| `cv_14d` | Volatility: standard deviation / mean of the daily market value over 14 days (0.10 = swings of about 10 %) |
| `trend` | Change per day: a straight line through log(market value) of the last 7 full days. -0.05 = falling about 5 % a day |
| `chg_24h`, `chg_7d` | Market value now against 24 h / 7 days ago |
| `tsm_sold_per_day`, `sale_rate` | TSM's sales figures, passed on by Umbral. The main demand signal |
| `est_sold_per_day` | **Our estimate**, from falls in listed quantity between scans at most 2 h apart, minus 30 % assumed to be cancellations and expiries. Shown only after 6 h of consecutive scans. A cross-check and fallback, not a sales count |
| `liquidity` | 0..1: grows with sales per day (log scale, full at 20/day), damped when the listed stock covers more than 3 days of sales |

## Trading screen

`ah serve`, then http://127.0.0.1:8050/trading. Two modes:

- **Flip i samme hus**: buy under the typical price, relist in the same house.
- **Mellom hus**: buy in one house, relist in the other at *its* typical price and cut. Blackwater
  takes 15 %, so a gap has to be wide to pay.

For each item (`ah/trading.py`):

| | |
|---|---|
| Buy | market value now (`mkt`), i.e. a handful of the cheapest units, not one stray listing |
| Sell | typical price in the selling house, minus `sell_undercut` |
| Profit per unit | after the AH cut and the expected loss of deposits on listings that expire |
| Units | the smaller of the cheap units on offer (`buyable_share` of listed) and sales per day x `hold_days` |
| Score | profit per unit x units x liquidity. A likely 5 g beats an unlikely 50 g |

Items are left out when the discount, profit, liquidity or typical price is under its threshold,
when the price swings more than `max_cv`, or when it **falls faster than `min_trend` per day**. A
discount against a 7-day median is no bargain in a market that falls every day. All thresholds
have defaults under `trading:` in `config.yaml` and can be changed per view in the UI.

Known limits:
- TSM's sales figures are region-wide averages per house, not per house. For the thin Blackwater
  market they probably overstate how fast an item sells there. Our own estimate
  (`est_sold_per_day`) becomes the better guide for Blackwater once a few days of hourly scans exist.
- On 2026-12-17 more than a third of all items were falling over 3 % a day. The whole economy is
  deflating, as is usual early in a new game, which matters for holding stock (step 5).

Profit per unit:
`sell × (1 − ah_cut) − buy − deposit × (1 − p_sell)`. The deposit is refunded when an item sells,
so only the expected share of expiring listings costs it. `deposit_pct` in `config.yaml` is a guess,
because the game bases the deposit on the vendor price, which the API does not give.

All thresholds and the estimate's assumptions are in `config.yaml` under `analysis:`.

## Data and its limits

- **Listings, not sales.** The API shows what is listed. Umbral passes on TSM's region-wide sales
  figures (`sold_per_day`, `sale_rate`), which the app stores as the best available measure of demand.
- **One row per item, not per auction.** `/items` gives lowest buyout (`minp`), market value
  (`mkt`, average of the cheapest 15 % of units), median (`med`), units listed (`qty`) and auction
  count (`n`). Individual auctions are not visible, so the app's own turnover estimate (step 3) is
  built from falls in quantity between scans and is an *estimate*: cancellations and expiries look
  like sales.
- **Short history.** Forever is new: the backfill reaches back to 2026-11-10.
- **What is stored:**
  - `prices_hourly`: every plain item, every scan, for 30 days (`storage.hourly_retention_days`).
  - `prices_daily`: one row per item and day, kept for good. Days we saw ourselves are rolled up from
    the hourly rows; older days come from Umbral's history.
  - `variants_latest`: random-suffix gear ("of the Bear") only as the latest scan. It is ~80 % of all
    rows and not trade goods, and storing it hourly would multiply the database fivefold.
- **AH cut and deposit** are in `config.yaml` per house: 5 % for faction houses and 15 % for
  Blackwater, as in Classic. Confirm these in Forever. The API has no vendor prices, so deposits can
  only be estimated.

The database (`data/ah.sqlite`) is not in git. It can be rebuilt from the API, except for the hourly
detail older than what Umbral keeps, so a Time Machine or iCloud copy of `data/` is worth having.
