"""Télécharge des bougies JOURNALIÈRES (MIDPOINT) sur plusieurs paires depuis TWS papier, en lecture seule.

    python telecharger_jour.py --ans 15

Écrit data/history/<PAIRE>_1d.csv. Aucun ordre, aucune donnée de compte.
"""
from __future__ import annotations

import argparse
import csv
from pathlib import Path

from ib_async import IB, Forex

PAIRES = ["EURUSD", "GBPUSD", "USDJPY", "AUDUSD", "USDCAD", "USDCHF", "NZDUSD", "EURGBP", "EURJPY"]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--ans", type=int, default=15)
    ap.add_argument("--port", type=int, default=7497)
    a = ap.parse_args()
    ib = IB()
    ib.connect("127.0.0.1", a.port, clientId=26, readonly=True, timeout=20)
    try:
        for p in PAIRES:
            c = Forex(p)
            ib.qualifyContracts(c)
            bars = ib.reqHistoricalData(c, endDateTime="", durationStr=f"{a.ans} Y", barSizeSetting="1 day",
                                        whatToShow="MIDPOINT", useRTH=False, formatDate=1, timeout=300)
            out = Path(f"data/history/{p}_1d.csv")
            with out.open("w", newline="") as f:
                w = csv.writer(f)
                w.writerow(["time", "open", "high", "low", "close"])
                for b in bars:
                    w.writerow([f"{b.date.isoformat()}T00:00:00+00:00", float(b.open), float(b.high),
                                float(b.low), float(b.close)])
            print(f"{p} : {len(bars)} jours, depuis {bars[0].date if bars else '-'}")
            ib.sleep(11)
    finally:
        ib.disconnect()


if __name__ == "__main__":
    main()
