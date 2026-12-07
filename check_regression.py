"""Vérifie les tests et rejoue un scénario EUR/USD synthétique hors ligne."""
from __future__ import annotations

import csv
import hashlib
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import perf_counter

ROOT = Path(__file__).resolve().parent
REFERENCE = ROOT / "tests" / "fixtures" / "replay_v1.json"
# Scénario qui doit déclencher l'arrêt sur perte journalière : frais réduits pour que des trades passent le
# filtre « objectif net de frais », et gaps d'ouverture qui exécutent des stops au-delà de leur niveau.
DAILY_HALT_REFERENCE = ROOT / "tests" / "fixtures" / "replay_arret_journalier.json"
DAILY_HALT_FEE = "0.5"  # avec gaps d'ouverture au-delà du stop : seule façon de franchir -2 % malgré le plafond


def write_scenario(directory: Path, gaps: bool = False) -> None:
    """Un prix en unités de 0,00001 EUR/USD évite les accumulations d'arrondis.
    gaps : toutes les 50 bougies, l'ouverture saute de 40 pips (sens alterné), au-delà d'un stop de 20 pips."""
    config = "mode: sim\nmarket:\n  symbols: [EURUSD]\nloop:\n  decision_interval_seconds: 300\n"
    (directory / "scenario.yaml").write_text(config, encoding="utf-8")
    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    price = 108000
    with (directory / "bars.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        writer.writerow(["time", "open", "high", "low", "close"])
        for i in range(600):
            if gaps and i % 50 == 25:
                price += 400 if (i // 50) % 2 else -400
            close = price + (6 if (i // 35) % 2 else -8)
            levels = (price, max(price, close) + 10, min(price, close) - 12, close)
            writer.writerow([(start + timedelta(minutes=i)).isoformat(), *(f"{v / 100000:.5f}" for v in levels)])
            price = close


def fingerprint(rows) -> dict:
    encoded = json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    return {"count": len(rows), "sha256": hashlib.sha256(encoded).hexdigest()}


def replay_snapshot(directory: Path, fee: str = "3.8", gaps: bool = False) -> dict:
    directory.mkdir(parents=True, exist_ok=True)
    write_scenario(directory, gaps)
    result = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(ROOT / "backtest.py"), "--config", "scenario.yaml",
         "--csv", "bars.csv", "--seed", "1", "--bar-minutes", "1", "--spread", "0.6",
         "--fee", fee, "--db", "replay.sqlite",
         # Scénario synthétique : 600 minutes de 07:00 à 16:59, toutes clôturées à 17:00.
         "--acquired-at", "2026-12-01T17:00:00Z"],
        cwd=directory, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8",
    )
    if result.returncode:
        print(result.stdout, file=sys.stderr)
        result.check_returncode()
    with closing(sqlite3.connect((directory / "replay.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        snapshot = {}
        for table in ("decisions", "orders", "equity", "events", "api_costs"):
            rows = db.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            snapshot[table] = fingerprint(rows)
    trades = json.loads((directory / "replay.trades.json").read_text(encoding="utf-8"))
    snapshot["trades"] = fingerprint(trades)
    net = re.search(r"^Résultat net\s*:\s*([+-]\d+\.\d+) EUR", result.stdout, re.MULTILINE)
    if net is None:
        raise ValueError("Résultat net absent du rapport de backtest")
    snapshot["net_eur"] = float(net.group(1))
    return snapshot


def daily_halt_triggered(directory: Path) -> bool:
    with closing(sqlite3.connect((directory / "replay.sqlite").as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT 1 FROM events WHERE kind='emergency_stop' AND detail LIKE 'perte journalière%'"
                          ).fetchone() is not None


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="interactivebot-check-") as temp:
        directory = Path(temp)
        start = perf_counter()
        tests = subprocess.run(
            [sys.executable, "-B", "-m", "pytest", "-q", "-p", "no:cacheprovider",
             "--basetemp", str(directory / "pytest"), str(ROOT / "tests")],
            cwd=directory,
        )
        print(f"tests_s={perf_counter() - start:.3f}", flush=True)
        if tests.returncode:
            return 1
        expected = json.loads(REFERENCE.read_text(encoding="utf-8"))
        start = perf_counter()
        actual = replay_snapshot(directory)
        print(f"backtest_s={perf_counter() - start:.3f}")
        halt_expected = json.loads(DAILY_HALT_REFERENCE.read_text(encoding="utf-8"))
        halt_dir = directory / "arret_journalier"
        halt_actual = replay_snapshot(halt_dir, DAILY_HALT_FEE, gaps=True)
        halted = daily_halt_triggered(halt_dir)

    failed = False
    for label, exp, act in (("v1", expected, actual), ("arrêt journalier", halt_expected, halt_actual)):
        differences = sorted(key for key in exp.keys() | act.keys() if exp.get(key) != act.get(key))
        for key in differences:
            print(f"Écart {label} {key} | attendu {exp.get(key)} | obtenu {act.get(key)}", file=sys.stderr)
        failed |= bool(differences)
    if not halted:
        print("Écart arrêt journalier | l'arrêt sur perte journalière ne s'est pas déclenché", file=sys.stderr)
        failed = True
    if failed:
        return 1
    print(f"Scénario v1 conforme. {actual['decisions']['count']} décisions, "
          f"{actual['orders']['count']} ordres, {actual['trades']['count']} trades simulés.")
    print(f"Scénario arrêt journalier conforme (frais {DAILY_HALT_FEE} EUR), arrêt déclenché. "
          f"{halt_actual['decisions']['count']} décisions, {halt_actual['orders']['count']} ordres, "
          f"{halt_actual['trades']['count']} trades simulés.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
