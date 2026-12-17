"""Load config.yaml (and an optional, uncommitted config.local.yaml on top)."""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
FACTIONS = ("alliance", "horde", "neutral")


@dataclass(frozen=True)
class HouseRules:
    ah_cut: float = 0.05
    deposit_pct: float = 0.05


@dataclass(frozen=True)
class AnalysisSettings:
    turnover_noise_share: float = 0.3
    turnover_max_gap_hours: float = 2.0
    turnover_min_hours: float = 6.0
    liquidity_full_at: float = 20.0
    own_estimate_min_hours: float = 48.0


@dataclass(frozen=True)
class TradingSettings:
    min_discount: float = 0.15  # mkt at least this far under typical
    min_profit_gold: float = 0.5  # per unit, after cut and expected deposit loss
    min_liquidity: float = 0.2
    min_typical_gold: float = 1.0
    max_cv: float = 1.0  # above this the "typical" price is not a reliable anchor
    min_trend: float = -0.03  # skip items whose price falls faster than this per day
    sell_undercut: float = 0.01
    hold_days: float = 2.0
    default_sell_probability: float = 0.5
    buyable_share: float = 0.15  # share of listed units assumed to be at about the mkt price


@dataclass(frozen=True)
class CraftSettings:
    min_profit_gold: float = 0.5  # per craft, after AH cut and expected deposit loss
    min_liquidity: float = 0.1  # of the product
    market_share: float = 0.1  # share of the product's daily sales you expect to take
    default_sell_probability: float = 0.5
    # recipe name pattern (fnmatch, case-insensitive) -> cooldown in days; the first match wins
    cooldowns: dict[str, float] = field(default_factory=dict)

    def cooldown_for(self, recipe_name: str) -> float | None:
        name = recipe_name.lower()
        for pattern, days in self.cooldowns.items():
            if fnmatch.fnmatchcase(name, pattern.lower()):
                return float(days)
        return None


@dataclass(frozen=True)
class Config:
    region: str = "eu"
    set_key: str = "B"
    factions: tuple[str, ...] = ("alliance",)
    database: Path = ROOT / "data" / "ah.sqlite"
    user_agent: str = "ah-rnd/0.1 (personal auction analysis app)"
    hourly_retention_days: int = 30
    house_rules: dict[str, HouseRules] = field(default_factory=dict)
    analysis: AnalysisSettings = field(default_factory=AnalysisSettings)
    trading: TradingSettings = field(default_factory=TradingSettings)
    crafting: CraftSettings = field(default_factory=CraftSettings)
    notify_macos: bool = False
    alert_cooldown_hours: float = 24.0

    def rules_for(self, faction: str) -> HouseRules:
        return self.house_rules.get(faction, HouseRules())


def _merge(base: dict, extra: dict) -> dict:
    out = dict(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _merge(out[key], value)
        else:
            out[key] = value
    return out


def _read(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text()) or {}


def load_config(root: Path = ROOT) -> Config:
    raw = _merge(_read(root / "config.yaml"), _read(root / "config.local.yaml"))
    factions = tuple(raw.get("factions", ["alliance"]))
    unknown = [f for f in factions if f not in FACTIONS]
    if unknown:
        raise ValueError(f"unknown faction(s) in config: {unknown}; use {FACTIONS}")
    db = Path(raw.get("database", "data/ah.sqlite"))
    rules = {name: HouseRules(**vals) for name, vals in (raw.get("houses") or {}).items()}
    return Config(
        region=raw.get("region", "eu"),
        set_key=str(raw.get("set", "B")),
        factions=factions,
        database=db if db.is_absolute() else root / db,
        user_agent=raw.get("user_agent", Config.user_agent),
        hourly_retention_days=int((raw.get("storage") or {}).get("hourly_retention_days", 30)),
        house_rules=rules,
        analysis=AnalysisSettings(**(raw.get("analysis") or {})),
        trading=TradingSettings(**(raw.get("trading") or {})),
        crafting=CraftSettings(**(raw.get("crafting") or {})),
        notify_macos=bool((raw.get("watchlist") or {}).get("notify_macos", False)),
        alert_cooldown_hours=float((raw.get("watchlist") or {}).get("alert_cooldown_hours", 24)),
    )
