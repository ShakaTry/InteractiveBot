"""Essai : contexte du calendrier économique envoyé à l'IA, sans regard vers l'avenir.

Un chiffre n'est montré qu'une fois son heure de publication passée ; les événements à venir n'ont que
leur nom, leur heure et leur importance."""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path


@lru_cache(maxsize=4)
def _load(path: str) -> list[dict]:
    evs = json.loads(Path(path).read_text(encoding="utf-8"))
    for e in evs:
        e["_t"] = datetime.fromisoformat(e["time"])
    return evs


def context(path: str, now: datetime, past_hours: int = 72, next_hours: int = 48) -> dict:
    recent, upcoming = [], []
    for e in _load(path):
        dt = (e["_t"] - now).total_seconds() / 3600
        if -past_hours <= dt <= 0:
            recent.append({"name": e["name"], "country": e["country"], "importance": e["importance"],
                           "hours_ago": round(-dt, 1), "actual": e["actual"], "previous": e["previous"],
                           "unit": e["unit"]})
        elif 0 < dt <= next_hours:
            upcoming.append({"name": e["name"], "country": e["country"], "importance": e["importance"],
                             "in_hours": round(dt, 1)})
    return {"recent_releases": recent[-12:], "upcoming_releases": upcoming[:12],
            "note": "chiffres publiés seulement (pas de prévisions d'analystes)"}
