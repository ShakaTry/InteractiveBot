"""Télécharge des bougies 1 HEURE (MIDPOINT) depuis TWS papier, en lecture seule, et liste les sources d'actualités.

    python telecharger_1h.py --annees 2 --paire EURUSD

Écrit data/history/<PAIRE>_1h.csv. Aucun ordre, aucune donnée de compte.
"""
from __future__ import annotations

import argparse
import csv
from datetime import datetime, timedelta, timezone
from pathlib import Path

from ib_async import IB, Forex


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--paire", default="EURUSD")
    ap.add_argument("--annees", type=int, default=2)
    ap.add_argument("--port", type=int, default=7497)
    ap.add_argument("--client-id", type=int, default=24)
    ap.add_argument("--news", action="store_true", help="lister les sources d'actualités et tester l'historique")
    a = ap.parse_args()
    ib = IB()
    ib.connect("127.0.0.1", a.port, clientId=a.client_id, readonly=True, timeout=20)
    try:
        c = Forex(a.paire)
        ib.qualifyContracts(c)
        rows, end = {}, ""
        for _ in range(a.annees):
            bars = ib.reqHistoricalData(c, endDateTime=end, durationStr="1 Y", barSizeSetting="1 hour",
                                        whatToShow="MIDPOINT", useRTH=False, formatDate=2, timeout=300)
            if not bars:
                break
            for b in bars:
                t = b.date if isinstance(b.date, datetime) else datetime.combine(b.date, datetime.min.time())
                t = t.astimezone(timezone.utc) if t.tzinfo else t.replace(tzinfo=timezone.utc)
                rows[t] = [t.isoformat(), float(b.open), float(b.high), float(b.low), float(b.close)]
            first = min(rows)
            print(f"  {len(bars)} bougies, début {first:%Y-%m-%d}")
            end = (first - timedelta(seconds=1)).strftime("%Y%m%d %H:%M:%S UTC")
            ib.sleep(11)
        out = Path(f"data/history/{a.paire}_1h.csv")
        with out.open("w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["time", "open", "high", "low", "close"])
            for t in sorted(rows):
                w.writerow(rows[t])
        print(f"{len(rows)} bougies écrites dans {out}")
        if a.news:
            provs = ib.reqNewsProviders()
            print("Sources d'actualités :", ", ".join(f"{p.code} ({p.name})" for p in provs) or "aucune")
            if provs:
                codes = "+".join(p.code for p in provs)
                h = ib.reqHistoricalNews(c.conId, codes, "2026-10-01 00:00:00", "2026-10-08 00:00:00", 50)
                print(f"Historique test (1-8 oct. 2026, EUR.USD) : {len(h or [])} titres")
                for n in (h or [])[:5]:
                    print("  ", n.time, n.providerCode, n.headline[:100])
    finally:
        ib.disconnect()


if __name__ == "__main__":
    main()
