"""Reprise r5 : sans --days, un CSV court mais exploitable (>= 30 bougies) produit des cycles comme en r3 ;
seule une fenêtre --days explicitement vide arrête le replay sans décision."""
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backtest
from bot.config import Config
from bot.replay import ReplayBroker
from test_replay_r3 import flat_bars, write_csv

T0 = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)


def run_cli(tmp_path, monkeypatch, n):
    write_csv(tmp_path / "b.csv", flat_bars(n))
    (tmp_path / "c.yaml").write_text("market:\n  bar_size: 1 min\nloop:\n  decision_interval_seconds: 60\n",
                                     encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["backtest.py", "--config", "c.yaml", "--csv", "b.csv", "--bar-minutes", "1",
                                      "--seed", "1", "--fee", "0", "--rand-rr", "2.6", "--max-cost", "0",
                                      "--db", "r.sqlite",
                                      "--acquired-at", (T0 + timedelta(minutes=n)).isoformat()])
    backtest.main()
    c = sqlite3.connect(tmp_path / "r.sqlite")
    return ([r[0] for r in c.execute("SELECT ts FROM decisions ORDER BY rowid")],
            c.execute("SELECT COUNT(*) FROM orders").fetchone()[0])


@pytest.mark.parametrize("n", [31, 119, 120])
def test_short_csv_without_days_decides_on_last_two_closes(tmp_path, monkeypatch, n):
    ts, orders = run_cli(tmp_path, monkeypatch, n)
    # préchauffage par défaut = min(120, n - 1) bougies : décisions aux clôtures des deux dernières bougies
    assert ts == [(T0 + timedelta(minutes=n - 1)).isoformat(), (T0 + timedelta(minutes=n)).isoformat()]
    assert orders >= 1                                   # graine 1 : BUY à la 1re décision


def test_broker_default_warmup_keeps_last_bar_for_trading():
    b = ReplayBroker(Config(mode="sim"), flat_bars(31))
    assert b.idx == 30 and not b.finished


def test_broker_explicit_empty_window_finishes():
    b = ReplayBroker(Config(mode="sim"), flat_bars(31), trade_from=31)
    assert b.finished


def test_broker_trade_from_last_bar_is_loaded():
    b = ReplayBroker(Config(mode="sim"), flat_bars(31), trade_from=30)
    assert b.idx == 31 and not b.finished and b.now == T0 + timedelta(minutes=31)
