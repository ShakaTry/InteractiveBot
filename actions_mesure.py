"""Mesure : l'IA, en lisant les actualités de résultats trimestriels, devine-t-elle si l'action fera mieux
ou moins bien que le S&P 500 (SPY) sur les 5 séances suivantes ?

Moment de décision : l'ouverture de la première séance après la publication. L'IA voit les titres des
7 derniers jours, le texte de l'article de résultats, les 20 dernières clôtures et le prix d'ouverture.
Le hasard fait 50 %. Données d'après juillet 2026 seulement (après la fin d'apprentissage du modèle).

    python actions_mesure.py --textes          # récupère le texte des articles (TWS papier ouvert, gratuit)
    python actions_mesure.py --n 200 --max-cost 5
    python actions_mesure.py --score
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import statistics
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

D = Path("data/actions")
CACHE = Path("results/actions_mesure.jsonl")
TEXTS = D / "_textes.json"
NY = ZoneInfo("America/New_York")
MODEL = "claude-opus-5-5"
PRICES = (4.0, 20.0, 0.20)
HORIZON = 5
COST = 0.001  # 0,1 % aller-retour (frais + écart achat/vente), prudent pour de grandes actions
EARN = re.compile(r"reports?.*(results|earnings)|announces .*results|delivers .*results|"
                  r"(beats?|miss(es)?|tops?|tumbles?|falls?|jumps?|soars?|plunges?|slides?|rises?|sinks?|surges?).*"
                  r"(earnings|results|estimates|views|expectations)|(earnings|results) (beat|miss|top)|"
                  r"(quarter|Q[1-4]).*(financial |operating )?results", re.I)
PREVIEW = re.compile(r"preview|ahead of|before .*earnings|to report|will report|what to expect|stock market today|"
                     r"dow jones futures|week ahead|to release|schedules?|conference call|webcast|sets the date|"
                     r"to (hold|host|announce|broadcast)|will (release|announce|host)|date for|timing|"
                     r"teleconference|could|should|reports? earnings (on |this |next |as |monday|tuesday|wednesday|"
                     r"thursday|friday|today|tomorrow)", re.I)

SYSTEM = """Tu es un analyste actions. Une entreprise américaine vient de publier ses résultats trimestriels.
On te donne les titres d'actualité récents, le texte d'un article sur ces résultats, les dernières clôtures
de l'action et du S&P 500 (SPY), et le prix d'ouverture de la séance où l'on décide.
Question : sur les 5 séances à partir de cette ouverture, l'action fera-t-elle MIEUX que le SPY ?

Donne p_beat, la probabilité qu'elle fasse mieux. Sans information, la bonne réponse est 0,50. Sois honnête
et calibré : éloigne-toi de 0,50 seulement si tu vois une vraie raison (surprise sur les résultats ou les
prévisions, réaction déjà visible dans l'ouverture, révisions d'analystes...). 0,30 et 0,70 sont aussi
risqués l'un que l'autre. reason : une phrase en français."""
SCHEMA = {"type": "object", "properties": {"p_beat": {"type": "number"}, "reason": {"type": "string"}},
          "required": ["p_beat", "reason"], "additionalProperties": False}


def load_prices(sym):
    with (D / f"{sym}_prix.csv").open() as f:
        return [(date.fromisoformat(r["date"]), float(r["open"]), float(r["close"])) for r in csv.DictReader(f)]


def events(debut="2026-07-15", fin="2026-11-27"):
    spy = load_prices("SPY")
    sidx = {d: k for k, (d, _, _) in enumerate(spy)}
    names = json.loads((D / "_noms.json").read_text(encoding="utf-8"))
    out = []
    for nf in sorted(D.glob("*_news.json")):
        sym = nf.name.split("_")[0]
        news = json.loads(nf.read_text(encoding="utf-8"))
        px = load_prices(sym)
        who = re.compile(rf"\b({re.escape(names.get(sym, sym))}|{sym}\b)", re.I)
        last = None
        for n in news:
            t = datetime.fromisoformat(n["t"])
            if not (debut <= n["t"][:10] <= fin) or not EARN.search(n["h"]) or PREVIEW.search(n["h"]):
                continue
            if not who.search(n["h"].split(":")[0] if n["h"].startswith(("Stock Market Today", "Dow Jones Futures")) else n["h"][:60]):
                continue
            if last and (t - last).days < 20:
                continue
            last = t
            local = t.astimezone(NY)
            day = local.date() if local.time() < dtime(9, 30) else local.date() + timedelta(days=1)
            k = next((j for j, (d, _, _) in enumerate(px) if d >= day), None)
            if k is None or k < 20 or k + HORIZON - 1 >= len(px) or px[k][0] not in sidx:
                continue
            s = sidx[px[k][0]]
            if s + HORIZON - 1 >= len(spy):
                continue
            r_stock = px[k + HORIZON - 1][2] / px[k][1] - 1
            r_spy = spy[s + HORIZON - 1][2] / spy[s][1] - 1
            decide = datetime.combine(px[k][0], dtime(9, 30), NY)
            heads = [f"{x['t'][:16]} {x['h']}" for x in news
                     if decide - timedelta(days=7) <= datetime.fromisoformat(x["t"]) < decide][-40:]
            out.append({"key": f"{sym}|{n['t']}", "sym": sym, "article": [n["p"], n["id"]], "headline": n["h"],
                        "decide": decide.isoformat(), "headlines": heads,
                        "closes": [[d.isoformat(), round(c, 2)] for d, _, c in px[k - 20:k]],
                        "spy_closes": [[d.isoformat(), round(c, 2)] for d, _, c in spy[s - 20:s]],
                        "open": round(px[k][1], 2), "spy_open": round(spy[s][1], 2),
                        "excess": r_stock - r_spy})
    return out


def fetch_texts(evs):
    from ib_async import IB
    texts = json.loads(TEXTS.read_text(encoding="utf-8")) if TEXTS.exists() else {}
    ib = IB()
    ib.connect("127.0.0.1", 7497, clientId=29, readonly=True, timeout=20)
    try:
        for e in evs:
            p, i = e["article"]
            if i in texts:
                continue
            try:
                a = ib.reqNewsArticle(p, i)
                txt = re.sub(r"<[^>]+>", " ", a.articleText or "")
                texts[i] = re.sub(r"\s+", " ", txt).strip()[:2500]
            except Exception as ex:
                texts[i] = ""
                print(f"  {e['sym']} : texte indisponible ({type(ex).__name__})")
            ib.sleep(0.3)
    finally:
        ib.disconnect()
        TEXTS.write_text(json.dumps(texts, ensure_ascii=False), encoding="utf-8")
    print(f"{sum(1 for e in evs if texts.get(e['article'][1]))} textes sur {len(evs)} événements")


def prompt(e, texts):
    return json.dumps({"ticker": e["sym"], "decision_time_new_york": e["decide"], "earnings_headline": e["headline"],
                       "earnings_article": texts.get(e["article"][1], ""), "recent_headlines_utc": e["headlines"],
                       "stock_daily_closes": e["closes"], "stock_open_today": e["open"],
                       "spy_daily_closes": e["spy_closes"], "spy_open_today": e["spy_open"]}, ensure_ascii=False)


def ask(client, content):
    resp = client.messages.create(
        model=MODEL, max_tokens=400,
        system=[{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}],
        messages=[{"role": "user", "content": content}],
        output_config={"effort": "low", "format": {"type": "json_schema", "schema": SCHEMA}})
    u = resp.usage
    cr = getattr(u, "cache_read_input_tokens", 0) or 0
    cw = getattr(u, "cache_creation_input_tokens", 0) or 0
    cost = (u.input_tokens * PRICES[0] + cw * PRICES[0] * 1.25 + cr * PRICES[2] + u.output_tokens * PRICES[1]) / 1e6
    return json.loads(next(b.text for b in resp.content if b.type == "text")), cost


def load_cache():
    if not CACHE.exists():
        return {}
    return {r["key"]: r for r in map(json.loads, CACHE.read_text(encoding="utf-8").splitlines()) if r}


def collect(evs, max_cost, workers):
    import anthropic
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise SystemExit("Variable ANTHROPIC_API_KEY absente.")
    texts = json.loads(TEXTS.read_text(encoding="utf-8")) if TEXTS.exists() else {}
    client = anthropic.Anthropic(max_retries=6)
    cache = load_cache()
    todo = [e for e in evs if e["key"] not in cache]
    spent, stop, lock = 0.0, threading.Event(), threading.Lock()
    print(f"{len(evs) - len(todo)} en cache, {len(todo)} à demander (plafond {max_cost} $)")

    def job(e):
        if stop.is_set():
            return None
        return e, *ask(client, prompt(e, texts))

    with ThreadPoolExecutor(workers) as ex, CACHE.open("a", encoding="utf-8") as f:
        for k, fu in enumerate(as_completed([ex.submit(job, e) for e in todo]), 1):
            try:
                r = fu.result()
            except Exception as er:
                print(f"  erreur : {type(er).__name__}: {er}")
                continue
            if r is None:
                continue
            e, ans, cost = r
            with lock:
                spent += cost
                f.write(json.dumps({"key": e["key"], "p": ans["p_beat"], "reason": ans["reason"],
                                    "cost": round(cost, 5)}, ensure_ascii=False) + "\n")
                f.flush()
                if spent >= max_cost:
                    stop.set()
            if k % 25 == 0:
                print(f"  {k}/{len(todo)}  dépensé {spent:.2f} $")
    print(f"Dépensé cette fois : {spent:.2f} $")


def score(evs):
    cache = load_cache()
    rows = [(min(1, max(0, float(cache[e["key"]]["p"]))), e) for e in evs if e["key"] in cache]
    print(f"\n{len(evs)} événements de résultats, {len(rows)} notés.")
    if not rows:
        return
    beat = statistics.mean(e["excess"] > 0 for _, e in rows)
    brier = statistics.mean((p - (e["excess"] > 0)) ** 2 for p, e in rows)
    print(f"L'action a battu le SPY dans {beat:.1%} des cas. Brier : IA {brier:.4f} / toujours 0,50 : 0.2500")
    ps = [p for p, _ in rows]
    print(f"Réponses : min {min(ps):.2f}, médiane {statistics.median(ps):.2f}, max {max(ps):.2f}")
    for s in (0.0, 0.05, 0.10, 0.15, 0.20):
        sel = [(p, e) for p, e in rows if abs(p - 0.5) > s]
        if not sel:
            continue
        good = statistics.mean((p > 0.5) == (e["excess"] > 0) for p, e in sel)
        pnl = [(1 if p > 0.5 else -1) * e["excess"] - COST for p, e in sel]
        print(f"  |p - 0,5| > {s:.2f} : {len(sel):3d} cas, bon sens {good:5.1%}, "
              f"gain moyen {statistics.mean(pnl):+.2%} par position (contre SPY, coûts compris)")


def baselines(evs):
    """Règles simples sans IA, pour comparer : suivre ou contrer l'écart d'ouverture."""
    res = {"suivre l'écart d'ouverture": [], "contrer l'écart d'ouverture": []}
    for e in evs:
        gap = (e["open"] / e["closes"][-1][1]) - (e["spy_open"] / e["spy_closes"][-1][1])
        side = 1 if gap > 0 else -1
        res["suivre l'écart d'ouverture"].append(side * e["excess"] - COST)
        res["contrer l'écart d'ouverture"].append(-side * e["excess"] - COST)
    for k, v in res.items():
        if v:
            print(f"Règle « {k} » : {statistics.mean(x > 0 for x in v):.1%} gagnants, "
                  f"{statistics.mean(v):+.2%} par position")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=200)
    ap.add_argument("--seed", type=int, default=3)
    ap.add_argument("--max-cost", type=float, default=5.0)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--textes", action="store_true")
    ap.add_argument("--score", action="store_true")
    ap.add_argument("--montrer", action="store_true")
    a = ap.parse_args()
    evs = events()
    print(f"{len(evs)} événements de résultats trouvés")
    baselines(evs)
    if a.textes:
        fetch_texts(evs)
        return
    pick = sorted(random.Random(a.seed).sample(evs, min(a.n, len(evs))), key=lambda e: e["key"])
    if a.montrer:
        texts = json.loads(TEXTS.read_text(encoding="utf-8")) if TEXTS.exists() else {}
        print(prompt(pick[0], texts)[:4000])
        return
    if not a.score:
        collect(pick, a.max_cost, a.workers)
    score(pick)


if __name__ == "__main__":
    main()
