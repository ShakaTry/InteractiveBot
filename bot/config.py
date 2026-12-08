"""Chargement et validation de la configuration."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, Field, model_validator

LEGACY_ROLLOVER_UTC = "21:45-22:15"  # ancienne valeur par défaut, fausse en heure d'été US


class IbkrCfg(BaseModel):
    host: str = "127.0.0.1"
    port: int = 7497
    client_id: int = 17
    account_currency: str = "EUR"


class MarketCfg(BaseModel):
    type: Literal["forex"] = "forex"
    symbols: list[str] = ["EURUSD"]
    bar_size: str = "1 min"
    history: str = "7200 S"
    no_trade_utc: list[str] = []
    friday_close_utc: str = "20:30"
    calendar_file: str | None = None  # essai : calendrier économique (construire_calendrier.py)
    # Rollover forex à 17h New York (21h UTC en été, 22h UTC en hiver). None = désactivé.
    rollover_ny: str | None = "16:45-17:15"

    @model_validator(mode="after")
    def _migrate_rollover(self):
        """Ancienne config (sans rollover_ny) : la plage UTC du rollover est remplacée par rollover_ny.
        Si rollover_ny est écrit explicitement, toutes les plages UTC sont respectées telles quelles."""
        if self.rollover_ny and "rollover_ny" not in self.model_fields_set:
            self.no_trade_utc = [r for r in self.no_trade_utc if r.replace(" ", "") != LEGACY_ROLLOVER_UTC]
        return self


class LoopCfg(BaseModel):
    decision_interval_seconds: int = Field(300, ge=30)
    max_holding_minutes: int = Field(60, ge=1)


class AiCfg(BaseModel):
    provider: Literal["anthropic"] = "anthropic"
    model: str = "claude-opus-5-5"
    effort: Literal["low", "medium", "high", "xhigh", "max"] = "low"
    max_tokens: int = 4000
    price_input_per_mtok: float = 4.0
    price_output_per_mtok: float = 20.0
    price_cache_read_per_mtok: float = 0.20
    monthly_budget_usd: float = 80
    daily_budget_usd: float = 4
    # Repli automatique si le modèle refuse une requête (non disponible sur Haiku 5.5)
    fallbacks: bool = True


class RiskCfg(BaseModel):
    risk_per_trade_pct: float = Field(0.5, gt=0, le=2)
    max_daily_loss_pct: float = Field(2.0, gt=0, le=10)
    max_trades_per_day: int = Field(10, ge=1)
    max_open_positions: int = Field(1, ge=1)
    max_leverage: float = Field(5, gt=0, le=30)
    min_confidence: float = Field(0.65, ge=0, le=1)
    min_stop_pips: float = 5
    max_stop_pips: float = 40
    min_reward_risk: float = 1.2
    max_spread_pips: float = 1.5
    entry_slippage_pips: float = 0.5
    kill_switch_file: str = "STOP.txt"
    sizing_capital_eur: float | None = 1000
    atr_stop_mult: float | None = None  # essai : stop de référence = ATR14 x ce multiple
    # Frais estimés d'un aller-retour (commissions IBKR), comptés dans la perte au stop.
    round_trip_fee_eur: float = Field(3.8, ge=0)
    # Glissement supposé à l'exécution du stop (0 = non modélisé), compté dans la perte au stop.
    stop_slippage_pips: float = Field(0.0, ge=0)
    # Perte globale max depuis le plus haut historique du capital : tout est fermé, réactivation manuelle.
    max_drawdown_pct: float = Field(10.0, gt=0, le=50)


class JournalCfg(BaseModel):
    sqlite_path: str = "data/journal.sqlite"
    log_file: str = "data/bot.log"


class Config(BaseModel):
    mode: Literal["sim", "paper", "live"] = "sim"
    dry_run: bool = False
    ibkr: IbkrCfg = IbkrCfg()
    market: MarketCfg = MarketCfg()
    loop: LoopCfg = LoopCfg()
    ai: AiCfg = AiCfg()
    risk: RiskCfg = RiskCfg()
    journal: JournalCfg = JournalCfg()


def load_config(path: str | Path) -> Config:
    with open(path, encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}
    cfg = Config.model_validate(raw)
    if cfg.mode == "live":
        # Garde-fou volontaire : le prototype ne trade pas en réel.
        raise SystemExit(
            "Mode 'live' bloqué dans ce prototype. Validez d'abord plusieurs semaines en compte papier."
        )
    return cfg
