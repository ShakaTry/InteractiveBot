"""Collecte, depuis TWS papier (lecture seule), les prix journaliers et les titres d'actualité d'une centaine
de grandes actions américaines, pour tester si l'IA lit mieux les actualités que le hasard.

    python actions_collecte.py --depuis 2026-07-01

Écrit data/actions/<SYM>_prix.csv et data/actions/<SYM>_news.json. Reprend où il s'était arrêté.
Note : reqHistoricalNews renvoie les titres publiés AVANT la date de début donnée ; on remonte donc page par page.
"""
from __future__ import annotations

import argparse
import csv
import json
from datetime import datetime, timezone
from pathlib import Path

from ib_async import IB, Stock

UNIVERS = """AAPL MSFT NVDA AMZN GOOGL META TSLA AVGO JPM V MA UNH XOM JNJ PG HD COST ABBV MRK CVX LLY PEP KO
ADBE CRM NFLX AMD INTC CSCO ORCL QCOM TXN IBM NOW INTU AMAT MU LRCX ADI PANW UBER SHOP PYPL BAC WFC GS MS C
SCHW AXP BLK SPGI CB PGR MMC TMO ABT DHR PFE BMY AMGN GILD ISRG MDT SYK VRTX REGN CVS CI ELV HCA WMT TGT LOW
MCD SBUX NKE DIS CMCSA T VZ TMUS BA CAT DE HON GE LMT RTX UPS UNP NEE DUK SO LIN APD SHW COP SLB EOG F GM
BKNG ABNB MAR CMG ORLY AZO""".split()
CODES = "BRFG+BRFUPDN+DJ-N+DJ-RT+DJ-RTA+DJ-RTE+DJ-RTG+DJNL"
OUT = Path("data/actions")


def prices(ib, c, sym):
    f = OUT / f"{sym}_prix.csv"
    if f.exists():
        return
    bars = ib.reqHistoricalData(c, endDateTime="", durationStr="1 Y", barSizeSetting="1 day",
                                whatToShow="TRADES", useRTH=True, formatDate=1, timeout=120)
    with f.open("w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["date", "open", "high", "low", "close", "volume"])
        for b in bars:
            w.writerow([b.date.isoformat(), b.open, b.high, b.low, b.close, float(b.volume)])


def news(ib, c, sym, depuis: datetime):
    f = OUT / f"{sym}_news.json"
    if f.exists():
        return len(json.loads(f.read_text(encoding="utf-8")))
    seen, start = {}, ""
    for _ in range(40):
        h = ib.reqHistoricalNews(c.conId, CODES, start, "", 300) or []
        new = [n for n in h if n.articleId not in seen]
        for n in new:
            t = n.time if n.time.tzinfo else n.time.replace(tzinfo=timezone.utc)
            seen[n.articleId] = {"t": t.isoformat(), "p": n.providerCode, "id": n.articleId,
                                 "h": n.headline.split("}", 1)[-1].strip()}
        if not new:
            break
        oldest = min(n.time for n in h)
        oldest = oldest if oldest.tzinfo else oldest.replace(tzinfo=timezone.utc)
        if oldest < depuis:
            break
        start = oldest.strftime("%Y-%m-%d %H:%M:%S.0")
        ib.sleep(1)
    items = sorted((v for v in seen.values() if v["t"] >= depuis.isoformat()), key=lambda v: v["t"])
    f.write_text(json.dumps(items, ensure_ascii=False), encoding="utf-8")
    return len(items)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--depuis", default="2026-07-01")
    ap.add_argument("--port", type=int, default=7497)
    a = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    depuis = datetime.fromisoformat(a.depuis).replace(tzinfo=timezone.utc)
    ib = IB()
    ib.connect("127.0.0.1", a.port, clientId=28, readonly=True, timeout=20)
    try:
        for sym in ["SPY"] + UNIVERS:
            c = Stock(sym, "SMART", "USD")
            if not ib.qualifyContracts(c):
                print(f"{sym} : introuvable")
                continue
            try:
                prices(ib, c, sym)
                n = news(ib, c, sym, depuis) if sym != "SPY" else 0
                print(f"{sym} : {n} titres", flush=True)
            except Exception as e:
                print(f"{sym} : erreur {type(e).__name__}: {e}", flush=True)
    finally:
        ib.disconnect()


if __name__ == "__main__":
    main()
