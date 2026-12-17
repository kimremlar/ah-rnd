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
| 3 | Calculations (median, volatility, moving averages, turnover, profit after cut) | next |
| 4 | Trading screen (incl. cross-house gaps) | |
| 5 | Phase screen + phase calendar | |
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
