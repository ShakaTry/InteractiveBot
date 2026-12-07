"""Rejoue des bougies historiques (CSV) à travers le moteur, comme si c'était en direct."""
from __future__ import annotations

import csv
import hashlib
import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .broker import SimBroker
from .features import Bar
from .fx import pip_size, split


def resample(bars: list[Bar], minutes: int) -> list[Bar]:
    """Regroupe des bougies 1 min en bougies de `minutes` minutes (alignées sur l'heure)."""
    if minutes <= 1:
        return bars
    out: list[Bar] = []
    key = None
    for b in bars:
        t = datetime.fromisoformat(b.time.replace("Z", "+00:00"))
        k = t.replace(minute=t.minute - t.minute % minutes, second=0, microsecond=0)
        if k != key:
            out.append(Bar(k.isoformat(), b.open, b.high, b.low, b.close))
            key = k
        else:
            last = out[-1]
            out[-1] = Bar(last.time, last.open, max(last.high, b.high), min(last.low, b.low), b.close)
    return out


def partial_aggregates(bars: list[Bar], minutes: int) -> list[str]:
    """Agrégats de `minutes` minutes auxquels il manque des bougies 1 min (horodatage d'ouverture)."""
    if minutes <= 1:
        return []
    seen: dict[str, set] = {}
    for b in bars:
        t = datetime.fromisoformat(b.time.replace("Z", "+00:00"))
        k = t.replace(minute=t.minute - t.minute % minutes, second=0, microsecond=0).isoformat()
        seen.setdefault(k, set()).add(t.replace(second=0, microsecond=0))  # minutes distinctes, pas les lignes
    return [k for k, m in seen.items() if len(m) < minutes]


def utc_instant(text: str) -> datetime:
    """Instant UTC d'un horodatage du CSV (sans fuseau : lu en UTC)."""
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    return t.replace(tzinfo=timezone.utc) if t.tzinfo is None else t.astimezone(timezone.utc)


def chronological(bars: list[Bar]) -> tuple[list[Bar], int]:
    """Tri stable sur l'instant UTC, avant déduplication et troncature : la « dernière minute » est la plus
    récente, pas la dernière ligne du fichier. Retourne (bougies, nb de lignes déplacées)."""
    ordered = sorted(bars, key=lambda b: utc_instant(b.time))
    return ordered, sum(1 for a, b in zip(bars, ordered) if a is not b)


def utc_times(bars: list[Bar]) -> list[Bar]:
    """Horodatages réécrits en UTC (+00:00) dès qu'une ligne porte un fuseau : l'agrégation et le comptage
    des minutes d'un agrégat se font alors sur l'instant, pas sur sa représentation (12:02+01:00 = 11:02 UTC).
    Fichier entièrement sans fuseau : inchangé (heures déjà lues en UTC)."""
    if all(datetime.fromisoformat(b.time.replace("Z", "+00:00")).tzinfo is None for b in bars):
        return bars
    return [Bar(utc_instant(b.time).isoformat(), b.open, b.high, b.low, b.close) for b in bars]


def dedupe_minutes(bars: list[Bar]) -> tuple[list[Bar], int]:
    """Écarte les lignes dont la minute a déjà été vue (1re occurrence gardée). Retourne (bougies, nb écartées)."""
    out, seen = [], set()
    for b in bars:
        t = utc_instant(b.time).replace(second=0, microsecond=0)
        if t not in seen:
            seen.add(t)
            out.append(b)
    return out, len(bars) - len(out)


def closed_minutes(bars: list[Bar], acquired_at: datetime) -> list[Bar]:
    """Garde les minutes dont la clôture était connue au relevé du CSV."""
    minute = timedelta(minutes=1)
    closed = []
    for bar in bars:
        opened = datetime.fromisoformat(bar.time)
        if opened.tzinfo is None:
            opened = opened.replace(tzinfo=timezone.utc)
        if opened + minute <= acquired_at:
            closed.append(bar)
    return closed


def live_history_len(history: str, bar_minutes: int) -> int:
    """Nombre de bougies que le bot reçoit en direct pour `market.history` (ex. « 2 D », « 7200 S »)."""
    try:
        n, unit = history.split()
        seconds = float(n) * {"S": 1, "D": 86400, "W": 7 * 86400}[unit.upper()[0]]
    except (ValueError, KeyError):
        return 120
    return int(seconds // (60 * bar_minutes))


def parse_csv(data: bytes) -> list[Bar]:
    rows = csv.DictReader(io.StringIO(data.decode("utf-8-sig"), newline=""))
    return [Bar(r["time"], float(r["open"]), float(r["high"]), float(r["low"]), float(r["close"])) for r in rows]


def load_csv(path: str) -> list[Bar]:
    return parse_csv(Path(path).read_bytes())


# Provenance déclarée d'un CSV : fichier voisin « <nom>.csv.meta.json », écrit au moment du téléchargement.
# {"format": "interactivebot.csv-provenance/1", "acquired_at": "2026-12-07T11:00:15Z",
#  "source": "IBKR reqHistoricalData MIDPOINT 1 min", "symbol": "EURUSD", "sha256": "<64 hex du CSV>"}
# Il n'est pris en compte que si l'empreinte correspond aux octets exacts du CSV lu.
PROVENANCE_FORMAT = "interactivebot.csv-provenance/1"


def provenance_path(csv_path: str | Path) -> Path:
    p = Path(csv_path)
    return p.with_name(p.name + ".meta.json")


def write_provenance(csv_path: str | Path, acquired_at: datetime, source: str, symbol: str) -> Path:
    """À appeler après l'écriture finale du CSV (par ex. dans download_history.py)."""
    if acquired_at.tzinfo is None:
        raise ValueError("acquired_at doit porter un fuseau")
    meta = {
        "format": PROVENANCE_FORMAT,
        "acquired_at": acquired_at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
        "source": source, "symbol": symbol,
        "sha256": hashlib.sha256(Path(csv_path).read_bytes()).hexdigest(),
    }
    path = provenance_path(csv_path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return path


def read_provenance(csv_path: str | Path, data: bytes, symbol: str, now: datetime) -> tuple[datetime | None, str]:
    """(heure d'acquisition déclarée, motif) ; None si absente ou invalide, avec le motif du rejet."""
    path = provenance_path(csv_path)
    try:
        meta = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, ""
    except (OSError, ValueError) as e:
        return None, f"provenance illisible ({e})"
    if not isinstance(meta, dict) or meta.get("format") != PROVENANCE_FORMAT:
        return None, "format de provenance inconnu"
    if meta.get("sha256") != hashlib.sha256(data).hexdigest():
        return None, "empreinte SHA-256 différente du CSV"
    if meta.get("symbol") != symbol:
        return None, f"symbole {meta.get('symbol')!r} différent de {symbol}"
    if not isinstance(meta.get("source"), str) or not meta["source"]:
        return None, "source manquante"
    try:
        acquired_at = datetime.fromisoformat(str(meta.get("acquired_at")).replace("Z", "+00:00"))
    except ValueError:
        return None, "acquired_at illisible"
    if acquired_at.tzinfo is None:
        return None, "acquired_at sans fuseau"
    if acquired_at > now:
        return None, "acquired_at dans le futur"
    return acquired_at, ""


class ReplayBroker(SimBroker):
    """Même logique d'exécution que le simulateur, mais sur de vraies bougies.

    Hypothèses prudentes (les prix du CSV sont des MIDPOINT) : spread fixe ; les sorties sont testées
    côté bid (position longue) ou ask (courte), donc le spread est payé à l'entrée et à la sortie ;
    si une bougie touche le stop ET l'objectif, le stop compte en premier ; un stop est exécuté
    avec le glissement configuré, et une bougie qui ouvre au-delà du stop (gap) l'exécute à
    l'ouverture. L'horloge vaut l'heure de CLÔTURE de la dernière bougie (horodatage = ouverture).
    """

    def __init__(self, cfg, bars: list[Bar], spread_pips: float = 0.6, fee_eur: float = 3.8,
                 eurusd: float = 1.08, start_equity: float = 1000.0, warmup: int = 120, bar_minutes: int = 1,
                 source_minutes: list[Bar] | None = None, trade_from: int | None = None):
        self.cfg = cfg
        self.symbol = cfg.market.symbols[0]
        self.data = bars
        self.idx = 0
        self.spread_pips = spread_pips
        self.fee_eur = fee_eur
        self.eurusd = eurusd
        self.account = "REPLAY"
        self.cash = start_equity
        self.prices = {self.symbol: bars[0].close}
        self.history = {self.symbol: []}
        self.history_len = max(120, live_history_len(cfg.market.history, bar_minutes))
        self.pos, self.trades = {}, []
        self.finished = False
        self.bar_minutes = bar_minutes
        # Bougies incomplètes (minutes manquantes) : jamais présentées au décideur, mais leurs extrêmes
        # observés comptent pour les positions ouvertes ; intervalles non observés avec position : signalés.
        self.partial_bars = partial_aggregates(source_minutes, bar_minutes) if source_minutes else []
        self._partial = set(self.partial_bars)
        self.unobserved_while_open: list[str] = []
        self.now = self._close_time(bars[0])
        # Préchauffage (historique seulement, aucune décision) :
        # - par défaut, `warmup` bougies au plus, en laissant toujours la dernière bougie au trading ;
        # - avec `trade_from` (fenêtre --days) : toutes les bougies jusqu'à la 1re de la fenêtre incluse, qui peut
        #   être la dernière ; trade_from >= len(bars) = fenêtre explicitement vide : terminé, aucune décision.
        if trade_from is None:
            n = min(warmup, len(bars) - 1)
        else:
            n = min(trade_from + 1, len(bars))
        for _ in range(n):
            self._tick()
        if trade_from is not None and trade_from >= len(bars):
            self.finished = True

    @staticmethod
    def _t(b: Bar) -> datetime:
        t = datetime.fromisoformat(b.time.replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)

    def _close_time(self, b: Bar) -> datetime:
        return self._t(b) + timedelta(minutes=self.bar_minutes)

    def _tick(self):
        if self.idx >= len(self.data):
            self.finished = True
            return
        b = self.data[self.idx]
        self.idx += 1
        s = self.symbol
        self.now = self._close_time(b)
        self.prices[s] = b.close
        self.history[s] = (self.history[s] + [b])[-self.history_len:]
        p = self.pos.get(s)
        if not p:
            return
        if self.idx >= 2 and self._t(b) > self._close_time(self.data[self.idx - 2]):
            self.unobserved_while_open.append(f"{self._close_time(self.data[self.idx - 2]).isoformat()}->{b.time}")
        if b.time in self._partial:
            self.unobserved_while_open.append(b.time)
        pip = pip_size(s)
        half, slip = self.spread_pips * pip / 2, self.cfg.risk.stop_slippage_pips * pip
        sign = 1 if p["units"] > 0 else -1  # long : on sort au bid (mid - demi-spread) ; court : au ask
        o, hi, lo = b.open - sign * half, b.high - sign * half, b.low - sign * half
        if (o <= p["sl"]) if sign > 0 else (o >= p["sl"]):
            # Ouverture au-delà du stop (gap) : exécuté à l'ouverture, pas au niveau du stop.
            self._realize(s, o - sign * slip, "stop")
        elif (lo <= p["sl"]) if sign > 0 else (hi >= p["sl"]):
            self._realize(s, p["sl"] - sign * slip, "stop")
        elif (hi >= p["tp"]) if sign > 0 else (lo <= p["tp"]):
            self._realize(s, p["tp"], "objectif")  # ordre limite : jamais mieux que son prix

    def _conv(self, ccy: str) -> float:
        if ccy == "EUR":
            return 1.0
        if ccy == "USD":
            return 1 / (self.prices[self.symbol] if self.symbol == "EURUSD" else self.eurusd)
        raise ValueError(f"Conversion {ccy}->EUR non gérée en replay ; utilisez une paire en EUR ou en USD")

    def _realize(self, s, price, why):
        p = self.pos.pop(s)
        pnl = p["units"] * (price - p["entry"]) * self._conv(split(s)[1]) - self.fee_eur
        self.cash += pnl
        self.trades.append({"symbol": s, "pnl": round(pnl, 2), "why": why, "time": self.now.isoformat()})

    async def equity_eur(self):
        eq = self.cash
        for s, p in self.pos.items():
            eq += p["units"] * (self.prices[s] - p["entry"]) * self._conv(split(s)[1])
        return eq

    async def quote(self, symbol):
        half = self.spread_pips * pip_size(symbol) / 2
        return self.prices[symbol] - half, self.prices[symbol] + half

    async def to_eur(self, ccy):
        return self._conv(ccy)

    def last_bar_partial(self) -> bool:
        """Vrai si la dernière bougie clôturée est incomplète : elle ne doit produire aucun signal."""
        h = self.history[self.symbol]
        return bool(h) and h[-1].time in self._partial

    def complete_bars(self, symbol) -> list[Bar]:
        return [b for b in self.history[symbol] if b.time not in self._partial]

    async def bars(self, symbol):
        """Bougies présentées au décideur : seulement des bougies complètes."""
        return self.complete_bars(symbol)

    async def sleep(self, seconds):
        """Attend `seconds` secondes d'horloge : se réveille à la première clôture de bougie à ou après
        l'échéance (jamais avant), en sautant d'un coup un trou de données. Si le CSV se termine avant
        l'échéance, le replay est terminé (`finished`) : aucun nouveau cycle de décision."""
        target = self.now + timedelta(seconds=seconds)
        self._tick()
        while self.now < target and self.idx < len(self.data):
            self._tick()
        if self.now < target:
            self.finished = True
