"""Transforme les bougies en un résumé compact envoyé à l'IA (moins de tokens = moins cher)."""
from __future__ import annotations

from dataclasses import dataclass
from statistics import mean


@dataclass
class Bar:
    time: str
    open: float
    high: float
    low: float
    close: float


def sma(values: list[float], n: int) -> float | None:
    return mean(values[-n:]) if len(values) >= n else None


def rsi(closes: list[float], n: int = 14) -> float | None:
    if len(closes) <= n:
        return None
    gains = losses = 0.0
    for a, b in zip(closes[-n - 1:-1], closes[-n:]):
        d = b - a
        gains += max(d, 0)
        losses += max(-d, 0)
    if losses == 0:
        return 100.0
    rs = gains / losses
    return 100 - 100 / (1 + rs)


def atr(bars: list[Bar], n: int = 14) -> float | None:
    if len(bars) <= n:
        return None
    trs = []
    for prev, cur in zip(bars[-n - 1:-1], bars[-n:]):
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    return mean(trs)


def previous_20_bar_range(bars: list[Bar]) -> dict | None:
    if len(bars) < 21:
        return None
    previous = bars[-21:-1]  # la dernière bougie clôturée sert de signal
    return {"high": max(b.high for b in previous), "low": min(b.low for b in previous)}


def summarize(symbol: str, bars: list[Bar], bid: float, ask: float, pip: float, bar_size: str = "1 min") -> dict:
    closes = [b.close for b in bars]
    last = closes[-1]

    def pips(x: float | None) -> float | None:
        return None if x is None else round(x / pip, 1)

    def ret(n: int) -> float | None:
        return pips(last - closes[-n - 1]) if len(closes) > n else None

    # 30 dernières bougies en pips relatifs au dernier prix (compact)
    recent = [
        [b.time[11:16], pips(b.open - last), pips(b.high - last), pips(b.low - last), pips(b.close - last)]
        for b in bars[-30:]
    ]
    return {
        "symbol": symbol,
        "bar_size": bar_size,
        "bid": bid,
        "ask": ask,
        "spread_pips": pips(ask - bid),
        "last_close": last,
        "move_pips_over_n_bars": {"5": ret(5), "15": ret(15), "60": ret(60)},
        "sma20_minus_price_pips": pips((sma(closes, 20) or last) - last),
        "sma60_minus_price_pips": pips((sma(closes, 60) or last) - last),
        "rsi14": None if rsi(closes) is None else round(rsi(closes), 1),
        "atr14_pips": pips(atr(bars)),
        "range_all_bars_pips": {"high": pips(max(b.high for b in bars) - last), "low": pips(min(b.low for b in bars) - last)},
        "last_30_bars_[time,o,h,l,c]_pips_vs_last": recent,
    }
