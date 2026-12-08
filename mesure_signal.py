"""Mesure du signal de l'IA : « le prix touchera-t-il d'abord +X ou -X ? » sur des moments tirés au hasard.

On ne fait pas de trades : on demande une probabilité, puis on compare à ce qui s'est vraiment passé.
Le hasard fait 50 %. Si l'IA ne fait pas nettement mieux que 50 %, inutile d'aller plus loin.

    python mesure_signal.py --n 300 --max-cost 4      # questions (appels en parallèle, cache)
    python mesure_signal.py --score                   # score seulement (gratuit, relit le cache)

Données utilisées : uniquement après juillet 2026 (fin d'apprentissage du modèle), pour qu'il ne
puisse pas « se souvenir » des prix. Aucune connexion IBKR, aucun ordre.
La clé est lue dans la variable d'environnement ANTHROPIC_API_KEY (jamais dans un fichier).
"""
from __future__ import annotations

import argparse
import json
import os
import random
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from bot.calendar import context as calendar_context
from recherche import PIP, Costs, Market, load_minutes

CACHE = Path("results/mesure_signal.jsonl")
MODEL = "claude-opus-5-5"
PRICES = (4.0, 20.0, 0.20)  # $ par million : entrée, sortie, lecture du cache
BARRIER_ATR = 1.5
MAX_HOURS = 48

SYSTEM = """Tu es un analyste du marché des changes. On te montre l'état de l'EUR/USD à un instant donné
(bougies d'une heure, bougies journalières, calendrier économique). Question : d'ici 48 heures, le prix
touchera-t-il d'abord la barrière HAUTE (prix + barrier_pips) ou la barrière BASSE (prix - barrier_pips) ?

Donne p_up, la probabilité que la barrière haute soit touchée la première. Les deux barrières sont à la même
distance : sans information, la bonne réponse est 0,50. Sois honnête et calibré : éloigne-toi de 0,50
seulement si tu vois une vraie raison (tendance, niveau, publication économique, écart de taux...),
et d'autant plus que la raison est forte. Il n'y a pas de bonne réponse « prudente » : 0,30 et 0,70 sont
aussi risqués l'un que l'autre. reason : une phrase en français."""

SCHEMA = {
    "type": "object",
    "properties": {"p_up": {"type": "number"}, "reason": {"type": "string"}},
    "required": ["p_up", "reason"],
    "additionalProperties": False,
}


def daily_closes(mk: Market, i: int, n: int = 20):
    days, out = {}, []
    for b in mk.h[: i + 1]:
        days[b.t.date()] = b.c
    for d, c in list(days.items())[-n:]:
        out.append([d.isoformat(), round(c, 5)])
    return out


def snapshot(mk: Market, i: int, cal: str | None) -> dict:
    a = mk.atr[i]
    now = mk.h[i].t.replace(minute=59)
    hours = [[b.t.strftime("%a %d/%m %H:%M"), round(b.o, 5), round(b.h, 5), round(b.l, 5), round(b.c, 5)]
             for b in mk.h[max(0, i - 47): i + 1]]
    snap = {
        "now_utc": now.strftime("%A %Y-%m-%d %H:%M UTC"),
        "price": round(mk.h[i].c, 5),
        "barrier_pips": round(BARRIER_ATR * a / PIP, 1),
        "atr14_1h_pips": round(a / PIP, 1),
        "hourly_bars_utc_ohlc": hours,
        "daily_closes": daily_closes(mk, i),
    }
    if cal:
        snap["economic_calendar"] = calendar_context(cal, now)
    return snap


def sample(mk: Market, n: int, seed: int, debut: str) -> list[int]:
    ok = [i for i, b in enumerate(mk.h)
          if b.t.isoformat() >= debut and mk.atr[i] and b.t.weekday() < 5 and 7 <= b.t.hour <= 16
          and (mk.h[-1].t - b.t).total_seconds() > (MAX_HOURS + 72) * 3600]
    return sorted(random.Random(seed).sample(ok, min(n, len(ok))))


def ask(client, snap: dict) -> tuple[dict, float]:
    resp = client.messages.create(
        model=MODEL, max_tokens=400,
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": json.dumps(snap, separators=(",", ":"), ensure_ascii=False)}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}},
    )
    u = resp.usage
    cr = getattr(u, "cache_read_input_tokens", 0) or 0
    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
    cost = (u.input_tokens * PRICES[0] + cw * PRICES[0] * 1.25 + cr * PRICES[2] + u.output_tokens * PRICES[1]) / 1e6
    text = next(b.text for b in resp.content if b.type == "text")
    return json.loads(text), cost


def load_cache() -> dict[str, dict]:
    if not CACHE.exists():
        return {}
    return {r["t"]: r for r in map(json.loads, CACHE.read_text(encoding="utf-8").splitlines()) if r}


def collect(mk: Market, idx: list[int], cal: str | None, max_cost: float, workers: int):
    import anthropic
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Variable ANTHROPIC_API_KEY absente.")
    client = anthropic.Anthropic(max_retries=6)
    cache = load_cache()
    todo = [i for i in idx if mk.h[i].t.isoformat() not in cache]
    spent, lock, stop = 0.0, threading.Lock(), threading.Event()
    CACHE.parent.mkdir(exist_ok=True)
    print(f"{len(idx) - len(todo)} déjà en cache, {len(todo)} à demander (plafond {max_cost} $)")

    def job(i):
        if stop.is_set():
            return None
        ans, cost = ask(client, snapshot(mk, i, cal))
        return i, ans, cost

    with ThreadPoolExecutor(workers) as ex, CACHE.open("a", encoding="utf-8") as f:
        futs = [ex.submit(job, i) for i in todo]
        for k, fu in enumerate(as_completed(futs), 1):
            try:
                r = fu.result()
            except Exception as e:  # une question ratée n'arrête pas la mesure
                print(f"  erreur : {type(e).__name__}: {e}")
                continue
            if r is None:
                continue
            i, ans, cost = r
            with lock:
                spent += cost
                f.write(json.dumps({"t": mk.h[i].t.isoformat(), "p_up": ans["p_up"], "reason": ans["reason"],
                                    "cost": round(cost, 5)}, ensure_ascii=False) + "\n")
                f.flush()
                if spent >= max_cost:
                    stop.set()
            if k % 25 == 0:
                print(f"  {k}/{len(todo)}  dépensé {spent:.2f} $")
    print(f"Dépensé cette fois : {spent:.2f} $")


def score(mk: Market, idx: list[int]):
    cache = load_cache()
    costs = Costs()
    rows = []
    for i in idx:
        r = cache.get(mk.h[i].t.isoformat())
        if not r:
            continue
        stop = BARRIER_ATR * mk.atr[i]
        res, _ = mk.outcome(i, 1, stop, stop, MAX_HOURS)  # +1 si la barrière haute est touchée d'abord
        if res is None:
            continue
        up = 1.0 if res > 0 else 0.0  # sans barrière touchée en 48 h : sens de la clôture
        p = min(1.0, max(0.0, float(r["p_up"])))
        rows.append((i, p, up, stop))
    if not rows:
        print("Rien à noter.")
        return
    n = len(rows)
    base = statistics.mean(u for _, _, u, _ in rows)
    brier = statistics.mean((p - u) ** 2 for _, p, u, _ in rows)
    brier_half = statistics.mean((0.5 - u) ** 2 for _, _, u, _ in rows)
    print(f"\n{n} réponses notées. La barrière haute est sortie en premier {base:.1%} du temps.")
    print(f"Score de Brier : IA {brier:.4f}  /  toujours 0,50 : {brier_half:.4f}  (plus bas = mieux)")
    ps = [p for _, p, _, _ in rows]
    print(f"Réponses de l'IA : min {min(ps):.2f}, médiane {statistics.median(ps):.2f}, max {max(ps):.2f}")
    for seuil in (0.0, 0.05, 0.10, 0.15, 0.20):
        sel = [(p, u, s, i) for i, p, u, s in rows if abs(p - 0.5) > seuil]
        if not sel:
            continue
        good = sum((p > 0.5) == (u == 1.0) for p, u, _, _ in sel) / len(sel)
        # trade dans le sens de l'IA, stop = objectif = barrière, frais et spread compris
        pnl = []
        for p, u, s, i in sel:
            r, _ = mk.outcome(i, 1 if p > 0.5 else -1, s, s, MAX_HOURS)
            pnl.append(r - costs.r(s / PIP))
        print(f"  |p - 0,5| > {seuil:.2f} : {len(sel):3d} cas, bon sens {good:5.1%}, "
              f"en trades : {statistics.mean(pnl):+.3f} R/trade, total {sum(pnl) * costs.risk_eur:+.0f} EUR")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="data/history/EURUSD.csv")
    ap.add_argument("--calendar", default="data/calendar.json")
    ap.add_argument("--debut", default="2026-09-14")
    ap.add_argument("--n", type=int, default=300)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--max-cost", type=float, default=4.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--score", action="store_true", help="noter sans appeler l'IA")
    ap.add_argument("--montrer", action="store_true", help="afficher une question type sans appeler l'IA")
    a = ap.parse_args()
    mk = Market(load_minutes(a.csv))
    idx = sample(mk, a.n, a.seed, a.debut)
    cal = a.calendar if Path(a.calendar).exists() else None
    if a.montrer:
        print(json.dumps(snapshot(mk, idx[0], cal), ensure_ascii=False)[:3000])
        return
    if not a.score:
        collect(mk, idx, cal, a.max_cost, a.workers)
    score(mk, idx)


if __name__ == "__main__":
    main()
