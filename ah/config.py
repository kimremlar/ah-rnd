"""Load config.yaml (and an optional, uncommitted config.local.yaml on top)."""

from __future__ import annotations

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
    )
