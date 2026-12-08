"""Construit data/calendar.json : publications économiques majeures avec leur date de PREMIÈRE publication
et le chiffre publié ce jour-là (vintages ALFRED de la Fed de Saint-Louis).

    python construire_calendrier.py --debut 2026-08-01

Clé gratuite requise dans la variable d'environnement FRED_API_KEY (jamais écrite dans un fichier).
Heures de publication : heures officielles habituelles (supposées), converties de New York en UTC.
Les prévisions des analystes ne sont pas incluses (pas de source gratuite).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dtime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
API = "https://api.stlouisfed.org/fred/series/observations"

# id FRED, nom, importance, heure New York, transformation, unité
SERIES = [
    ("PAYEMS", "Emplois non agricoles US (NFP), variation", "haute", "08:30", "diff", "milliers"),
    ("UNRATE", "Taux de chômage US", "haute", "08:30", "level", "%"),
    ("CPIAUCSL", "Inflation US (CPI), sur un mois", "haute", "08:30", "pct", "%"),
    ("CPILFESL", "Inflation sous-jacente US (CPI core), sur un mois", "haute", "08:30", "pct", "%"),
    ("PCEPILFE", "Inflation PCE sous-jacente US, sur un mois", "moyenne", "08:30", "pct", "%"),
    ("RSAFS", "Ventes au détail US, sur un mois", "moyenne", "08:30", "pct", "%"),
    ("A191RL1Q225SBEA", "PIB US, croissance annualisée", "haute", "08:30", "level", "%"),
    ("ICSA", "Inscriptions hebdomadaires au chômage US", "moyenne", "08:30", "level", "personnes"),
]


def fetch(series_id: str, key: str, start: str) -> list[dict]:
    q = urllib.parse.urlencode({
        "series_id": series_id, "api_key": key, "file_type": "json",
        "realtime_start": start, "realtime_end": "9999-12-31",
        "observation_start": (date.fromisoformat(start).replace(day=1).isoformat()),
    })
    with urllib.request.urlopen(f"{API}?{q}", timeout=60) as r:
        return json.load(r)["observations"]


def first_releases(rows: list[dict]) -> dict[str, tuple[str, float]]:
    """Pour chaque période : (date de première publication, valeur publiée ce jour-là)."""
    out: dict[str, tuple[str, float]] = {}
    for r in rows:
        if r["value"] in (".", ""):
            continue
        d, rt = r["date"], r["realtime_start"]
        if d not in out or rt < out[d][0]:
            out[d] = (rt, float(r["value"]))
    return out


def asof(rows: list[dict], period: str, day: str):
    """Valeur de la période telle qu'on la connaissait le jour `day` (même vintage pour tout le calcul)."""
    for r in rows:
        if r["date"] == period and r["realtime_start"] <= day <= r["realtime_end"] and r["value"] not in (".", ""):
            return float(r["value"])
    return None


def change(kind, cur, prev):
    if cur is None:
        return None
    if kind == "level":
        return cur
    if prev is None:
        return None
    return round(cur - prev, 1) if kind == "diff" else round((cur / prev - 1) * 100, 2)


def build(key: str, start: str) -> list[dict]:
    events = []
    hist = date.fromordinal(date.fromisoformat(start).toordinal() - 400).isoformat()
    for sid, name, imp, hhmm, kind, unit in SERIES:
        rows = fetch(sid, key, hist)
        rel = first_releases(rows)
        periods = sorted(rel)
        for i, p in enumerate(periods):
            rdate = rel[p][0]
            if rdate < start or i < 2:
                continue
            p1, p2 = periods[i - 1], periods[i - 2]
            v0, v1, v2 = asof(rows, p, rdate), asof(rows, p1, rdate), asof(rows, p2, rdate)
            actual, previous = change(kind, v0, v1), change(kind, v1, v2)
            h, m = map(int, hhmm.split(":"))
            t = datetime.combine(date.fromisoformat(rdate), dtime(h, m), NY).astimezone(timezone.utc)
            events.append({"time": t.isoformat(), "name": name, "country": "US", "importance": imp,
                           "period": p, "actual": actual, "previous": previous, "unit": unit, "source": f"FRED {sid}"})
        time.sleep(1)
    # Décisions de taux : dates publiées par la Fed et la BCE (voir README de l'essai), résultat lu dans FRED.
    events += rate_decisions(key, start)
    events.sort(key=lambda e: e["time"])
    return events


FOMC = ["2026-09-16", "2026-10-28", "2026-12-09"]            # 14:00 New York
ECB = ["2026-09-10", "2026-10-29", "2026-12-17"]             # 14:15 Francfort


def rate_on(rows, day: str):
    """Valeur en vigueur le lendemain de la décision (première publication connue)."""
    best = None
    for r in rows:
        if r["value"] in (".", "") or r["date"] > day:
            continue
        best = float(r["value"])
    return best


def rate_decisions(key: str, start: str) -> list[dict]:
    out = []
    for sid, name, days, hhmm, tz in (("DFEDTARU", "Décision de taux de la Fed (borne haute)", FOMC, "14:00", NY),
                                       ("ECBDFR", "Décision de taux de la BCE (taux de dépôt)", ECB, "14:15", ZoneInfo("Europe/Berlin"))):
        q = urllib.parse.urlencode({"series_id": sid, "api_key": key, "file_type": "json", "observation_start": start})
        with urllib.request.urlopen(f"{API}?{q}", timeout=60) as r:
            rows = json.load(r)["observations"]
        for d in days:
            if d < start:
                continue
            nxt = (date.fromisoformat(d).toordinal() + 10)  # taux en vigueur après la décision (BCE : effet ~6 jours après)
            after = rate_on(rows, date.fromordinal(nxt).isoformat())
            before = rate_on(rows, date.fromordinal(date.fromisoformat(d).toordinal() - 1).isoformat())
            h, m = map(int, hhmm.split(":"))
            t = datetime.combine(date.fromisoformat(d), dtime(h, m), tz).astimezone(timezone.utc)
            out.append({"time": t.isoformat(), "name": name, "country": "US" if sid == "DFEDTARU" else "Zone euro",
                        "importance": "haute", "period": d, "actual": after, "previous": before, "unit": "%",
                        "source": f"FRED {sid}"})
        time.sleep(1)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--debut", default="2026-08-01")
    ap.add_argument("--out", default="data/calendar.json")
    a = ap.parse_args()
    key = os.environ.get("FRED_API_KEY")
    if not key:
        sys.exit("Variable FRED_API_KEY absente.")
    ev = build(key, a.debut)
    Path(a.out).write_text(json.dumps(ev, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{len(ev)} événements écrits dans {a.out}")


if __name__ == "__main__":
    main()
