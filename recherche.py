"""Backtest RAPIDE pour la recherche (quelques secondes au lieu de plusieurs minutes).

Il ne passe pas par le moteur du bot : il rejoue directement les bougies 1 minute pour savoir
si un trade touche d'abord son stop ou son objectif. À utiliser pour trier les idées ;
une idée qui tient ici est ensuite revérifiée avec backtest.py (moteur complet).

    python recherche.py                      # hasard + grille de cassures sur tout le CSV
    python recherche.py --debut 2026-09-01   # seulement à partir d'une date

Hypothèses (prudentes) : prix MIDPOINT, spread payé (0,6 pip par défaut), frais fixes par
aller-retour, et si stop et objectif sont touchés dans la même minute on compte le stop.
Les résultats sont en R : +1 R = on gagne ce qu'on risquait, -1 R = stop touché.
"""
from __future__ import annotations

import argparse
import bisect
import csv
import random
import statistics
from dataclasses import dataclass
from datetime import datetime, timedelta

PIP = 0.0001


@dataclass
class Bar:
    t: datetime
    o: float
    h: float
    l: float
    c: float


def load_minutes(path: str, debut: str | None = None, fin: str | None = None) -> list[Bar]:
    out = []
    with open(path, newline="") as f:
        for r in csv.DictReader(f):
            if debut and r["time"] < debut:
                continue
            if fin and r["time"] >= fin:
                continue
            out.append(Bar(datetime.fromisoformat(r["time"]), float(r["open"]), float(r["high"]),
                           float(r["low"]), float(r["close"])))
    return out


def to_hours(minutes: list[Bar]) -> list[Bar]:
    hours: list[Bar] = []
    for m in minutes:
        key = m.t.replace(minute=0, second=0, microsecond=0)
        if hours and hours[-1].t == key:
            b = hours[-1]
            b.h, b.l, b.c = max(b.h, m.h), min(b.l, m.l), m.c
        else:
            hours.append(Bar(key, m.o, m.h, m.l, m.c))
    return hours


def atr(hours: list[Bar], n: int = 14) -> list[float | None]:
    out: list[float | None] = [None] * len(hours)
    trs = []
    for i in range(1, len(hours)):
        p = hours[i - 1].c
        trs.append(max(hours[i].h - hours[i].l, abs(hours[i].h - p), abs(hours[i].l - p)))
        if len(trs) >= n:
            out[i] = sum(trs[-n:]) / n
    return out


class Market:
    def __init__(self, minutes: list[Bar]):
        self.m = minutes
        self.mt = [b.t for b in minutes]
        self.h = to_hours(minutes)
        self.atr = atr(self.h)
        self.bar = timedelta(hours=1)

    def outcome(self, i: int, side: int, stop: float, target: float, max_hours: int = 48):
        """Trade ouvert à la clôture de l'heure i. Renvoie (R brut, heure de sortie)."""
        entry = self.h[i].c
        start = self.h[i].t + self.bar
        end = start + timedelta(hours=max_hours)
        k = bisect.bisect_left(self.mt, start)
        while k < len(self.m) and self.mt[k] < end:
            b = self.m[k]
            adverse = (entry - b.l) if side > 0 else (b.h - entry)
            favorable = (b.h - entry) if side > 0 else (entry - b.l)
            if adverse >= stop:
                return -1.0, b.t
            if favorable >= target:
                return target / stop, b.t
            k += 1
        if k >= len(self.m):
            return None, None  # fin des données : trade non conclu
        last = self.m[k - 1]
        return side * (last.c - entry) / stop, last.t


@dataclass
class Costs:
    spread_pips: float = 0.6
    fee_eur: float = 2.5      # aller-retour
    risk_eur: float = 50.0    # 1 % de 5 000 EUR

    def r(self, stop_pips: float) -> float:
        return self.spread_pips / stop_pips + self.fee_eur / self.risk_eur


def run(mk: Market, signals, stop_mult: float, rr: float, costs: Costs, max_hours=48):
    """signals : liste (i, side). Une seule position à la fois. Renvoie la liste des R nets."""
    res, busy_until = [], None
    for i, side in signals:
        a = mk.atr[i]
        if a is None or (busy_until and mk.h[i].t < busy_until):
            continue
        stop = stop_mult * a
        r, exit_t = mk.outcome(i, side, stop, rr * stop, max_hours)
        if r is None:
            continue
        res.append(r - costs.r(stop / PIP))
        busy_until = exit_t
    return res


def breakout_signals(mk: Market, n: int):
    s = []
    for i in range(n, len(mk.h)):
        hi = max(b.h for b in mk.h[i - n:i])
        lo = min(b.l for b in mk.h[i - n:i])
        if mk.h[i].c > hi:
            s.append((i, 1))
        elif mk.h[i].c < lo:
            s.append((i, -1))
    return s


def random_signals(mk: Market, seed: int, p: float = 0.05):
    rng = random.Random(seed)
    return [(i, rng.choice((1, -1))) for i in range(15, len(mk.h)) if rng.random() < p]


def summary(rs: list[float], costs: Costs) -> str:
    if not rs:
        return "0 trade"
    win = sum(r > 0 for r in rs) / len(rs)
    tot = sum(rs)
    return (f"{len(rs):4d} trades  gagnants {win:5.1%}  moyenne {statistics.mean(rs):+.3f} R  "
            f"total {tot:+7.1f} R  = {tot * costs.risk_eur:+8.0f} EUR")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="data/history/EURUSD.csv")
    ap.add_argument("--debut")
    ap.add_argument("--fin")
    ap.add_argument("--hasard", type=int, default=200, help="nombre de tirages au hasard")
    a = ap.parse_args()
    mk = Market(load_minutes(a.csv, a.debut, a.fin))
    costs = Costs()
    print(f"{len(mk.m)} minutes, {len(mk.h)} heures, du {mk.h[0].t:%d/%m/%Y} au {mk.h[-1].t:%d/%m/%Y}")
    print(f"Coûts : spread {costs.spread_pips} pip, frais {costs.fee_eur} EUR pour {costs.risk_eur} EUR risqués\n")

    for stop_mult, rr in ((1.5, 1.5), (1.5, 1.0)):
        totals = [sum(run(mk, random_signals(mk, s), stop_mult, rr, costs)) for s in range(a.hasard)]
        totals.sort()
        print(f"Hasard, stop {stop_mult} ATR, objectif {rr}x : médiane {statistics.median(totals) * costs.risk_eur:+.0f} EUR, "
              f"5 % des tirages au-dessus de {totals[int(0.95 * len(totals))] * costs.risk_eur:+.0f} EUR")
    print("\nCassures (lookback n heures, stop en ATR 1h, objectif en multiple du stop) :")
    for n in (10, 20, 50):
        sig = breakout_signals(mk, n)
        for stop_mult in (1.0, 1.5, 2.0):
            for rr in (1.0, 1.5, 2.0, 3.0):
                print(f"  n={n:2d} stop={stop_mult} obj={rr} : {summary(run(mk, sig, stop_mult, rr, costs), costs)}")


if __name__ == "__main__":
    main()
