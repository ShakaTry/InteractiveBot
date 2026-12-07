"""Reprise r4 : plafond 0 = aucun appel Claude même à prix nul, plafond fini exigé, calendrier --days
(1re clôture admissible = dernière bougie, fenêtre sans clôture)."""
import math
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backtest
import bot.decision as decision_mod
from bot.decision import Usage, hold
from test_replay_r3 import FakeAnthropic, flat_bars, write_csv

THU = datetime(2026, 11, 26, 10, tzinfo=timezone.utc)


def closed_at(bars):
    """Données synthétiques entièrement clôturées : borne d'acquisition explicite à la fin de la dernière minute."""
    end = datetime.fromisoformat(bars[-1].time) + timedelta(minutes=1)
    return ["--acquired-at", end.isoformat()]

MON = datetime(2026, 11, 30, 8, tzinfo=timezone.utc)


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setattr(decision_mod.anthropic, "Anthropic", FakeAnthropic)
    FakeAnthropic.calls = 0
    monkeypatch.chdir(tmp_path)

    def go(bars, *extra, config="market:\n  bar_size: 1 min\nloop:\n  decision_interval_seconds: 60\n"):
        write_csv(tmp_path / "b.csv", bars)
        (tmp_path / "c.yaml").write_text(config, encoding="utf-8")
        db = tmp_path / f"r{len(list(tmp_path.glob('r*.sqlite')))}.sqlite"
        monkeypatch.setattr(sys, "argv", ["backtest.py", "--config", "c.yaml", "--csv", "b.csv", "--bar-minutes", "1",
                                          "--db", str(db), *closed_at(bars), *extra])
        backtest.main()
        c = sqlite3.connect(db)
        return ([r[0] for r in c.execute("SELECT ts FROM decisions ORDER BY rowid")],
                c.execute("SELECT COUNT(*) FROM events WHERE kind = 'error'").fetchone()[0])
    return go


# ---------------------------------------------------------------- plafond
FREE_PRICES = ("ai:\n  price_input_per_mtok: 0\n  price_output_per_mtok: 0\n  price_cache_read_per_mtok: 0\n")


def test_zero_cap_refuses_claude_even_when_prices_are_zero(run):
    ts, errors = run(flat_bars(135), "--ai", "--max-cost", "0",
                     config="market:\n  bar_size: 1 min\nloop:\n  decision_interval_seconds: 60\n" + FREE_PRICES)
    assert FakeAnthropic.calls == 0 and errors == 0 and ts


def test_zero_cap_wrapper_refuses_paid_but_not_free():
    broker = SimpleNamespace(last_bar_partial=lambda: False)

    class Paid:
        calls = 0

        def decide(self, m, p):
            Paid.calls += 1
            return hold("payant"), Usage(0, 0, 0, 0, 0.0, "m")

    d = backtest.ReplayDecider(Paid(), broker, None, 0.0, call_bound=lambda m, p: 0.0)
    dec, _ = d.decide({}, {})
    assert Paid.calls == 0 and dec.reasoning.startswith("plafond IA du backtest")
    free = backtest.ReplayDecider(Paid(), broker, None, 0.0)
    free.decide({}, {})
    assert Paid.calls == 1


@pytest.mark.parametrize("cap", ["inf", "nan", "-1", "-inf"])
def test_cli_rejects_non_finite_or_negative_cap(run, cap):
    with pytest.raises(SystemExit):
        run(flat_bars(135), "--ai", "--max-cost", cap)
    assert FakeAnthropic.calls == 0


# ---------------------------------------------------------------- calendrier --days
def test_days_first_admissible_close_is_the_last_bar(run):
    """130 minutes le jeudi puis UNE minute le lundi, --days 1 : aucune décision avant lundi 08:01."""
    ts, errors = run(flat_bars(130, start=THU) + flat_bars(1, start=MON), "--days", "1")
    assert errors == 0
    assert all(datetime.fromisoformat(t) >= MON + timedelta(minutes=1) for t in ts)
    assert ts == [(MON + timedelta(minutes=1)).isoformat()]  # une décision à la seule clôture admissible


def test_days_window_without_any_close_gives_no_decision(run):
    ts, errors = run(flat_bars(200, start=THU), "--days", "0.0001")   # fenêtre de 8,6 s < une bougie
    assert ts == [] and errors == 0


def test_days_window_covering_whole_file_starts_at_engine_minimum(run):
    ts, _ = run(flat_bars(200, start=THU), "--days", "1")
    assert ts[0] == (THU + timedelta(minutes=30)).isoformat()    # pas de préchauffage disponible : 30 bougies du moteur
