"""Suivi de tendance en JOURNALIER sur plusieurs paires et 15 ans (backtest rapide, gratuit).

    python recherche_jour.py

Règles testées, fixées à l'avance (pas d'optimisation) :
  - cassure N jours : achat si la clôture dépasse le plus haut des N jours précédents (vente si sous le plus bas) ;
  - croisement de moyenne mobile N jours : on prend le sens du prix par rapport à sa moyenne quand il change.
Sortie : stop à k ATR(14 jours), objectif à r fois le stop, ou au bout de 60 jours.
Coûts : spread 1 pip (2 sur les croisées), frais 2,5 EUR pour 50 EUR risqués, et un coût de portage
prudent de 2,5 % par an sur le montant investi (IBKR fait payer la devise empruntée).
Résultats en R ; les deux moitiés de la période sont montrées pour voir si ça tient dans le temps.
"""
from __future__ import annotations

import statistics
from datetime import timedelta

from recherche import Costs, Market, load_minutes

PAIRES = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "EURJPY"]
CARRY = 0.025
MAX_DAYS = 60
SPLIT = "2019-01-01"


def market(p):
    mk = Market(load_minutes(f"data/history/{p}_1d.csv"))
    mk.bar = timedelta(days=1)
    return mk


def breakout(mk, n):
    h, s = mk.h, []
    for i in range(n, len(h)):
        hi, lo = max(b.h for b in h[i - n:i]), min(b.l for b in h[i - n:i])
        if h[i].c > hi:
            s.append((i, 1))
        elif h[i].c < lo:
            s.append((i, -1))
    return s


def sma_cross(mk, n):
    h, s, prev = mk.h, [], None
    for i in range(n, len(h)):
        m = sum(b.c for b in h[i - n + 1:i + 1]) / n
        side = 1 if h[i].c > m else -1
        if prev is not None and side != prev:
            s.append((i, side))
        prev = side
    return s


def trades(mk, p, sig, k, rr):
    pip = 0.01 if p.endswith("JPY") else 0.0001
    costs = Costs(spread_pips=1.0 if "USD" in p else 2.0)
    out, busy = [], None
    for i, side in sig:
        a = mk.atr[i]
        if a is None or (busy and mk.h[i].t < busy):
            continue
        stop = k * a
        r, t_exit = mk.outcome(i, side, stop, rr * stop, max_hours=24 * MAX_DAYS)
        if r is None:
            continue
        days = max(1, (t_exit - mk.h[i].t).days)
        carry_r = CARRY * days / 365 / (stop / mk.h[i].c)
        out.append((mk.h[i].t.isoformat(), r - costs.r(stop / pip) - carry_r))
        busy = t_exit
    return out


def line(rs):
    if not rs:
        return "   0 trade"
    v = [r for _, r in rs]
    return f"{len(v):4d} trades {statistics.mean(v):+.3f} R/trade total {sum(v):+6.1f} R"


def main():
    mks = {p: market(p) for p in PAIRES}
    print(f"{len(PAIRES)} paires, du {mks['EURUSD'].h[0].t:%Y-%m-%d} au {mks['EURUSD'].h[-1].t:%Y-%m-%d}\n")
    rules = [("cassure 20 j", lambda m: breakout(m, 20)), ("cassure 50 j", lambda m: breakout(m, 50)),
             ("cassure 100 j", lambda m: breakout(m, 100)), ("MM 50 j", lambda m: sma_cross(m, 50)),
             ("MM 100 j", lambda m: sma_cross(m, 100)), ("MM 200 j", lambda m: sma_cross(m, 200))]
    for name, f in rules:
        sigs = {p: f(mks[p]) for p in PAIRES}
        for k, rr in ((2.0, 2.0), (2.0, 3.0), (3.0, 3.0)):
            allr = [x for p in PAIRES for x in trades(mks[p], p, sigs[p], k, rr)]
            first = [x for x in allr if x[0] < SPLIT]
            second = [x for x in allr if x[0] >= SPLIT]
            pos = sum(sum(r for _, r in trades(mks[p], p, sigs[p], k, rr)) > 0 for p in PAIRES)
            print(f"{name:14s} stop {k} ATR obj {rr}x | tout {line(allr)} | avant 2019 {line(first)} | "
                  f"depuis 2019 {line(second)} | paires gagnantes {pos}/{len(PAIRES)}")
        print()


if __name__ == "__main__":
    main()
