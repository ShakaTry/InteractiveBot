"""Utilitaires forex : pips, conversions de devise."""
from __future__ import annotations


def pip_size(symbol: str) -> float:
    return 0.01 if symbol.endswith("JPY") else 0.0001


def split(symbol: str) -> tuple[str, str]:
    return symbol[:3], symbol[3:]


def round_to_tick(price: float, tick: float) -> float:
    return round(round(price / tick) * tick, 10)
