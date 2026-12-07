"""Télécharge des bougies 1 minute depuis IBKR (TWS/Gateway papier ouvert) vers un CSV pour le backtest.

    python download_history.py --symbol EURUSD --days 20

Pour 90 jours, prévoir jusqu'à 270 fenêtres et environ 9 minutes de pauses
dans le cas maximal, plus le temps de réponse et les éventuelles reprises.
Les fenêtres entièrement fermées selon les horaires réguliers sont ignorées.
Une fermeture exceptionnelle (p. ex. jour férié) peut empêcher la validation.
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import json
import sqlite3
import sys
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from itertools import groupby
from pathlib import Path
from tempfile import NamedTemporaryFile
from zoneinfo import ZoneInfo

from ib_async import IB, Forex, RequestError

from bot.config import load_config


MINUTE = timedelta(minutes=1)
WINDOW = timedelta(hours=8)
RETRY_DELAYS = (0, 15, 30)
SUNDAY_OPENING_GRACE_MINUTES = 15  # Horaire MIDPOINT à confirmer sur TWS papier.
NEW_YORK = ZoneInfo("America/New_York")
BAR_SIZE = "1 min"
DATA_TYPE = "MIDPOINT"
CSV_HEADER = ["time", "open", "high", "low", "close"]


def open_minutes(start: datetime, end: datetime):
    minute = start
    while minute < end:
        local = minute.astimezone(NEW_YORK)
        clock = (local.hour, local.minute)
        weekday = local.weekday()
        closed = (
            weekday == 5
            or (weekday == 4 and clock >= (17, 0))
            or (weekday == 6 and clock < (17, 0))
            or (weekday < 4 and (17, 0) <= clock < (17, 15))
        )
        if not closed:
            yield minute
        minute += MINUTE


def calendar_exemption(minute: datetime, closures: set[date], sunday_grace: int) -> str | None:
    local = minute.astimezone(NEW_YORK)
    if local.date() in closures:
        return f"Fermeture déclarée le {local.date()} (New York)"
    if local.weekday() == 6 and local.hour == 17 and local.minute < sunday_grace:
        return "Bord de réouverture du dimanche (horaire MIDPOINT à confirmer sur TWS)"
    return None


def report_gaps(missing: list[datetime], reason: str = "") -> None:
    first = last = missing[0]
    for minute in missing[1:] + [None]:
        if minute == last + MINUTE:
            last = minute
            continue
        count = (last - first) // MINUTE + 1
        print(f"AVERTISSEMENT : {count} minute(s) manquante(s) de {first.isoformat()} "
              f"à {last.isoformat()} (inclus). {reason}".rstrip())
        first = last = minute


async def download_window(ib, connection, contract, start, end, required):
    window_rows = {}
    last_error = None
    for delay in RETRY_DELAYS:
        if delay:
            print(f"Nouvel essai pour la fenêtre jusqu’à {end.isoformat()} dans {delay} s.")
            await asyncio.sleep(delay)
        try:
            if not ib.isConnected():
                await ib.connectAsync(**connection)
                await ib.qualifyContractsAsync(contract)
            bars = await ib.reqHistoricalDataAsync(
                contract, end, "28800 S", BAR_SIZE, DATA_TYPE, False, formatDate=2,
            )
        except RequestError as error:
            if error.code != 162:
                raise
            last_error = error
            continue
        except (OSError, TimeoutError) as error:
            last_error = error
            continue

        for bar in bars:
            minute = bar.date.astimezone(timezone.utc)
            if start <= minute < end:
                t = minute.isoformat()
                window_rows[t] = [t, float(bar.open), float(bar.high), float(bar.low), float(bar.close)]
        if required.issubset(window_rows):
            print(f"{end:%Y-%m-%d %H:%M} UTC : {len(window_rows)} bougies")
            return window_rows

    missing = [datetime.fromisoformat(t) for t in sorted(required.difference(window_rows))]
    if missing:
        report_gaps(missing)
    raise RuntimeError(
        f"Historique incomplet du {start.isoformat()} au {end.isoformat()} "
        f"après {len(RETRY_DELAYS)} essais. CSV précédent conservé."
    ) from last_error


def publish_csv(out: Path, rows: dict[str, list], expected: set[str]) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    ordered_times = sorted(rows)
    temp_path = None
    try:
        with NamedTemporaryFile(
            mode="w", newline="", encoding="utf-8", dir=out.parent, suffix=".tmp", delete=False,
        ) as file:
            temp_path = Path(file.name)
            writer = csv.writer(file)
            writer.writerow(CSV_HEADER)
            writer.writerows(rows[t] for t in ordered_times)

        with temp_path.open(newline="", encoding="utf-8") as file:
            reader = csv.reader(file)
            header = next(reader, None)
            written_times = [row[0] if len(row) == len(CSV_HEADER) else None for row in reader]
        if header != CSV_HEADER or written_times != ordered_times or not expected.issubset(written_times):
            raise RuntimeError("CSV temporaire incomplet. CSV précédent conservé.")
        temp_path.replace(out)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)


@contextmanager
def download_cache(path: Path | None, parameters: str, end: datetime):
    if path is None:
        with NamedTemporaryFile(prefix="interactivebot-history-", suffix=".sqlite", delete=False) as file:
            path = Path(file.name)
        new = True
    else:
        path = path.resolve(strict=True)
        new = False

    print(f"Cache de reprise : {path}", flush=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as db:
        with db:
            if new:
                db.execute("CREATE TABLE download (parameters TEXT, end TEXT)")
                db.execute("CREATE TABLE windows (end TEXT PRIMARY KEY, bars TEXT NOT NULL)")
                db.execute("INSERT INTO download VALUES (?, ?)", (parameters, end.isoformat()))
            else:
                saved_parameters, saved_end = db.execute("SELECT parameters, end FROM download").fetchone()
                if saved_parameters != parameters:
                    raise RuntimeError("La source IBKR ou les options ne correspondent pas au cache de reprise.")
                end = datetime.fromisoformat(saved_end)
        yield db, end
    path.unlink()


def cached_window(db, start: datetime, end: datetime, required: set[str]):
    record = db.execute("SELECT bars FROM windows WHERE end = ?", (end.isoformat(),)).fetchone()
    if record is None:
        return None
    rows = json.loads(record[0])
    if not required.issubset(rows) or any(
        not start.isoformat() <= t < end.isoformat() or len(bar) != len(CSV_HEADER) or bar[0] != t
        for t, bar in rows.items()
    ):
        return None
    return rows


def show_sessions(rows: dict[str, list]) -> None:
    def session_date(t):
        local = datetime.fromisoformat(t).astimezone(NEW_YORK)
        return local.date() + timedelta(days=local.hour >= 17)

    for session, times in groupby(sorted(rows), key=session_date):
        first = last = next(times)
        for last in times:
            pass
        print(f"Séance {session} (New York) : {first} à {last} UTC.")


async def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default="config.yaml", metavar="CHEMIN",
                    help="Fichier de configuration IBKR (par défaut : config.yaml)")
    ap.add_argument("--symbol", default="EURUSD")
    ap.add_argument("--days", type=int, default=20)
    ap.add_argument("--fermeture", type=date.fromisoformat, action="append", default=[],
                    help="Date civile New York de fermeture exceptionnelle (répétable)")
    ap.add_argument("--marge-ouverture-dimanche", type=int, default=SUNDAY_OPENING_GRACE_MINUTES,
                    choices=range(SUNDAY_OPENING_GRACE_MINUTES + 1), metavar="0-15",
                    help="Minutes tolérées à partir de 17:00 dimanche à New York (à confirmer sur TWS)")
    ap.add_argument("--reprendre", type=Path, help="Fichier SQLite du cache de reprise affiché au départ")
    ap.add_argument("--verifier", action="store_true", help="Afficher les bornes des séances sur deux jours. Code 1 si aucune séance.")
    args = ap.parse_args()
    if args.days < 1:
        ap.error("--days doit être positif")
    try:
        cfg = load_config(args.config)
    except FileNotFoundError:
        ap.error(f"{args.config} introuvable : utilisez --config CHEMIN")
    connection = dict(
        host=cfg.ibkr.host, port=cfg.ibkr.port, clientId=cfg.ibkr.client_id + 1, timeout=10, readonly=True,
    )

    ib = IB()
    ib.RaiseRequestErrors = True
    rows: dict[str, list] = {}
    coverage: set[str] = set()
    days = 2 if args.verifier else args.days
    closures = set(args.fermeture)
    contract = Forex(args.symbol)
    settings = json.dumps({
        "version": 2,
        "source": {
            "host": connection["host"],
            "port": connection["port"],
            "symbol": args.symbol,
            "exchange": contract.exchange,
            "bar_size": BAR_SIZE,
            "data_type": DATA_TYPE,
        },
        "days": days,
        "verify": args.verifier,
        "sunday_grace": args.marge_ouverture_dimanche,
        "closures": sorted(day.isoformat() for day in closures),
    }, sort_keys=True)
    end = datetime.now(timezone.utc).replace(second=0, microsecond=0)
    with download_cache(args.reprendre, settings, end) as (db, end):
        start = end - timedelta(days=days)
        window_end = end
        requested = False
        warnings = {}
        try:
            while window_end > start:
                window_start = window_end - WINDOW
                required = set()
                exempt = {}
                for minute in open_minutes(window_start, window_end):
                    reason = calendar_exemption(minute, closures, args.marge_ouverture_dimanche)
                    if reason is None:
                        required.add(minute.isoformat())
                    else:
                        exempt[minute] = reason
                if required or exempt:
                    window_rows = cached_window(db, window_start, window_end, required)
                    if window_rows is None:
                        # Une fenêtre ne contenant qu'une fermeture déclarée n'a pas
                        # besoin d'être demandée. Le bord du dimanche reste observé.
                        if not required and all(minute.astimezone(NEW_YORK).date() in closures for minute in exempt):
                            window_rows = {}
                        else:
                            if requested:
                                await asyncio.sleep(2)
                            window_rows = await download_window(
                                ib, connection, contract, window_start, window_end, required,
                            )
                            requested = True
                        with db:
                            db.execute("INSERT OR REPLACE INTO windows VALUES (?, ?)",
                                       (window_end.isoformat(), json.dumps(window_rows, allow_nan=False)))
                    rows.update(window_rows)
                    coverage.update(required)
                    warnings.update({minute: reason for minute, reason in exempt.items()
                                     if minute.isoformat() not in window_rows})
                window_end = window_start
        finally:
            ib.disconnect()

        for reason, minutes in groupby(sorted(warnings), key=warnings.__getitem__):
            report_gaps(list(minutes), reason)
        if args.verifier:
            if not rows:
                print("Aucune séance dans la fenêtre de deux jours.", file=sys.stderr)
                return 1
            show_sessions(rows)
        else:
            if not rows:
                raise RuntimeError("Aucune bougie dans la période demandée. CSV précédent conservé.")
            out = Path("data/history") / f"{args.symbol}.csv"
            publish_csv(out, rows, coverage)
            print(f"{len(rows)} bougies écrites dans {out}")


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
