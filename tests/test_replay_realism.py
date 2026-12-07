"""Réalisme du replay : horloge à la clôture, sorties au bid/ask, attente en temps, historique du direct,
agrégats partiels, --days, plafond IA strict, référence aléatoire paramétrable."""
import asyncio
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import backtest
from bot.config import Config
from bot.decision import RandomDecider, hold
from bot.engine import Engine
from bot.features import Bar
from bot.journal import Journal
from bot.replay import ReplayBroker, resample

T0 = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)  # mardi, marché ouvert


def flat_bars(n, price=1.08, start=T0, step_min=1):
    return [Bar((start + timedelta(minutes=i * step_min)).isoformat(), price, price + 0.0001, price - 0.0001, price)
            for i in range(n)]


def bar(minute, o, h, l, c):
    return Bar((T0 + timedelta(minutes=minute)).isoformat(), o, h, l, c)


def broker_with(units, after, *, spread=0.6, slip=0.0, sl=1.078, tp=1.083):
    cfg = Config(mode="sim")
    cfg.risk.stop_slippage_pips = slip
    b = ReplayBroker(cfg, flat_bars(130) + after, spread_pips=spread, fee_eur=0.0, warmup=130)
    b.pos["EURUSD"] = {"units": units, "entry": 1.08, "sl": sl, "tp": tp}
    return b


# ---------------------------------------------------------------- horloge et anticipation
def test_decision_dated_at_close_of_5min_aggregate(tmp_path):
    """Cas du Relecteur : l'agrégat 09:25 (09:25-09:29) n'est connu qu'à 09:30 ; la décision doit être datée 09:30."""
    one_min = flat_bars(24 * 60, start=datetime(2026, 12, 1, 0, tzinfo=timezone.utc))
    bars = resample(one_min, 5)
    cfg = Config(mode="sim")
    broker = ReplayBroker(cfg, bars, bar_minutes=5)
    seen = []

    class Spy:
        def decide(self, market, position):
            seen.append((broker.now, broker.history["EURUSD"][-1].time))
            return hold("espion"), None

    eng = Engine(cfg, broker, Spy(), Journal(str(tmp_path / "j.sqlite"), clock=lambda: broker.now),
                 clock=lambda: broker.now, publish_status=False)
    asyncio.run(eng.run(max_cycles=40))
    assert seen
    for now, last_open in seen:
        # la dernière bougie vue est terminée : ouverture + 5 min == heure de la décision
        assert datetime.fromisoformat(last_open) + timedelta(minutes=5) == now
    # ex. : l'agrégat de 10:10 (10:10-10:14) est utilisé par la décision de 10:15, pas de 10:10
    assert any(now.strftime("%H:%M") == "10:15" and last.endswith("10:10:00+00:00") for now, last in seen)


def test_no_future_bar_reaches_decider(tmp_path):
    bars = [Bar((T0 + timedelta(minutes=i)).isoformat(), *(1 + i * 1e-5,) * 4) for i in range(300)]
    cfg = Config(mode="sim")
    broker = ReplayBroker(cfg, bars, fee_eur=0)
    seen = []

    class Spy:
        def decide(self, market, position):
            seen.append((broker.now, market["last_close"]))
            return hold("espion"), None

    eng = Engine(cfg, broker, Spy(), Journal(str(tmp_path / "j.sqlite"), clock=lambda: broker.now),
                 clock=lambda: broker.now, publish_status=False)
    asyncio.run(eng.run())
    assert seen
    for now, last_close in seen:
        known = [b.close for b in bars if datetime.fromisoformat(b.time) + timedelta(minutes=1) <= now]
        assert last_close == known[-1]


# ---------------------------------------------------------------- agrégats partiels
def test_partial_aggregates_are_reported():
    one_min = flat_bars(12)            # 08:00-08:11 -> 08:00 (5), 08:05 (5), 08:10 (2 : partiel)
    one_min.pop(7)                     # 08:07 manquante -> 08:05 partiel aussi
    bars = resample(one_min, 5)
    cfg = Config(mode="sim")
    b = ReplayBroker(cfg, bars, bar_minutes=5, warmup=0, source_minutes=one_min)
    assert [t[11:16] for t in b.partial_bars] == ["08:05", "08:10"]


# ---------------------------------------------------------------- sorties au bid / ask
def test_long_target_needs_bid():
    b = broker_with(10000, [bar(130, 1.0801, 1.0830, 1.0800, 1.0805)])   # mid = objectif, bid en dessous
    b.step(1)
    assert "EURUSD" in b.pos and not b.trades
    b = broker_with(10000, [bar(130, 1.0801, 1.08304, 1.0800, 1.0805)])
    b.step(1)
    assert b.trades[0]["why"] == "objectif"


def test_long_stop_on_bid_with_slippage():
    b = broker_with(10000, [bar(130, 1.0800, 1.0801, 1.07802, 1.0800)], slip=0.5)  # mid au-dessus, bid dessous
    b.step(1)
    assert b.trades[0]["why"] == "stop"
    assert b.trades[0]["pnl"] == pytest.approx(10000 * (1.078 - 0.00005 - 1.08) / 1.08, abs=0.01)


def test_short_exits_on_ask():
    b = broker_with(-10000, [bar(130, 1.0790, 1.0795, 1.0770, 1.0790)], sl=1.082, tp=1.077)
    b.step(1)
    assert "EURUSD" in b.pos                     # ask bas 1.07703 > objectif
    b = broker_with(-10000, [bar(130, 1.0800, 1.08198, 1.0790, 1.0790)], sl=1.082, tp=1.077)
    b.step(1)
    assert b.trades[0]["why"] == "stop"          # ask haut 1.08201 >= stop


def test_gap_through_stop_kept_from_integrated_batch():
    b = broker_with(10000, [bar(130, 1.0770, 1.0775, 1.0765, 1.0772)], spread=0.6, slip=0.5)
    b.step(1)
    assert b.trades[0]["pnl"] == pytest.approx(10000 * (1.0770 - 0.00003 - 0.00005 - 1.08) / 1.0772, abs=0.01)


def test_same_bar_stop_and_target_counts_stop():
    b = broker_with(10000, [bar(130, 1.0800, 1.0840, 1.0770, 1.0800)])
    b.step(1)
    assert b.trades[0]["why"] == "stop"


# ---------------------------------------------------------------- attente et historique
def test_sleep_never_wakes_before_deadline():
    """Relecteur : 3 attentes de 420 s sur des bougies de 5 min n'avançaient que de 300 s chacune."""
    cfg = Config(mode="sim")
    b = ReplayBroker(cfg, flat_bars(200, step_min=5), bar_minutes=5)
    for _ in range(3):
        before = b.now
        asyncio.run(b.sleep(420))
        assert b.now - before >= timedelta(seconds=420)
        assert b.now - before == timedelta(minutes=10)     # première clôture de bougie après l'échéance


def test_sleep_counts_time_across_data_gap():
    cfg = Config(mode="sim")
    b = ReplayBroker(cfg, flat_bars(130) + flat_bars(50, start=T0 + timedelta(hours=6)))
    asyncio.run(b.sleep(900))                              # 10 bougies avant le trou puis la 1re après
    assert b.now == T0 + timedelta(hours=6, minutes=1)
    asyncio.run(b.sleep(900))
    assert b.now == T0 + timedelta(hours=6, minutes=16)


def test_history_matches_live_request():
    cfg = Config(mode="sim")
    cfg.market.history = "2 D"
    b = ReplayBroker(cfg, flat_bars(700, step_min=5), bar_minutes=5, warmup=650)
    assert len(b.history["EURUSD"]) == 576


# ---------------------------------------------------------------- --days, budget, référence aléatoire
def write_csv(path, bars):
    with path.open("w", encoding="utf-8") as f:
        f.write("time,open,high,low,close\n")
        for b in bars:
            f.write(f"{b.time},{b.open},{b.high},{b.low},{b.close}\n")


def test_days_window_has_no_decision_before_its_start(tmp_path, monkeypatch):
    """Relecteur : données du jeudi puis du lundi, --days 1 : aucune décision avant le début de la fenêtre."""
    thu = datetime(2026, 11, 26, 8, tzinfo=timezone.utc)
    mon = datetime(2026, 11, 30, 8, tzinfo=timezone.utc)
    write_csv(tmp_path / "b.csv", flat_bars(360, start=thu) + flat_bars(131, start=mon))
    (tmp_path / "c.yaml").write_text("market:\n  bar_size: 1 min\nloop:\n  decision_interval_seconds: 300\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["backtest.py", "--config", "c.yaml", "--csv", "b.csv", "--days", "1",
                                      "--bar-minutes", "1", "--db", "r.sqlite"])
    backtest.main()
    start = mon + timedelta(minutes=131) - timedelta(days=1)
    ts = [datetime.fromisoformat(r[0]) for r in sqlite3.connect(tmp_path / "r.sqlite").execute("SELECT ts FROM decisions")]
    assert ts and min(ts) >= start and min(ts) >= mon


def test_last_days_separates_warmup_from_window():
    bars = flat_bars(300) + flat_bars(300, start=T0 + timedelta(days=3))
    kept, first = backtest.last_days(bars, 1.0, 1, warmup=120)
    assert first == 120 and kept[first].time == bars[300].time and len(kept) == 420


class Paid:
    """Décideur payant factice : chaque appel coûte `cost` $ (inscrit au journal comme le ferait le moteur)."""
    def __init__(self, journal, cost):
        self.journal, self.cost, self.calls = journal, cost, 0

    def decide(self, market, position):
        self.calls += 1
        self.journal.db.execute("INSERT INTO api_costs VALUES('t','m',0,0,0,?)", (self.cost,))
        from bot.decision import Usage
        return hold("payant"), Usage(0, 0, 0, 0, self.cost, "m")   # coût renvoyé, comme ClaudeDecider


class FakeBroker:
    def last_bar_partial(self):
        return False


def test_paid_guard_reserves_a_safe_bound(tmp_path):
    """Exemple du Relecteur : 0,08 $ dépensés, plafond 0,13 $, prochain appel jusqu'à 0,06 $ : refusé."""
    j = Journal(str(tmp_path / "c.sqlite"))
    j.db.execute("INSERT INTO api_costs VALUES('t','m',0,0,0,0.04)")
    j.db.execute("INSERT INTO api_costs VALUES('t','m',0,0,0,0.04)")
    inner = Paid(j, 0.06)
    d = backtest.ReplayDecider(inner, FakeBroker(), j, 0.13, call_bound=lambda m, p: 0.06)
    dec, usage = d.decide({}, {})
    assert inner.calls == 0 and "plafond" in dec.reasoning
    assert j.spent_usd("") <= 0.13


def test_paid_guard_never_exceeds_cap(tmp_path):
    import random
    j = Journal(str(tmp_path / "c.sqlite"))
    rng = random.Random(5)

    class Var(Paid):
        def decide(self, market, position):
            self.cost = rng.uniform(0, 0.05)       # coût réel toujours <= borne
            return super().decide(market, position)

    d = backtest.ReplayDecider(Var(j, 0), FakeBroker(), j, 1.0, call_bound=lambda m, p: 0.05)
    for _ in range(500):
        d.decide({}, {})
    assert 0.95 <= j.spent_usd("") <= 1.0


def test_free_deciders_are_never_blocked_by_cap(tmp_path):
    j = Journal(str(tmp_path / "c.sqlite"))
    j.db.execute("INSERT INTO api_costs VALUES('t','m',0,0,0,9.99)")
    d = backtest.ReplayDecider(RandomDecider(1), FakeBroker(), j, 0.0)     # call_bound=None : gratuit
    assert any(d.decide({}, {"units": 0})[0].action != "HOLD" for _ in range(50))


def test_claude_call_bound_covers_worst_case():
    from bot.config import AiCfg
    from bot.features import summarize
    ai = AiCfg()
    bound = backtest.claude_call_bound(ai)
    market = summarize("EURUSD", flat_bars(576, step_min=5), 1.0799, 1.0801, 0.0001, "5 mins")
    b = bound(market, {"units": 0, "minutes_held": 0})
    assert b >= ai.max_tokens * ai.price_output_per_mtok / 1e6   # toute la sortie autorisée
    assert b > 0.0113                                            # appel Opus le plus cher mesuré


# ---------------------------------------------------------------- bougies incomplètes
def test_partial_bar_gives_no_signal_and_is_not_shown_as_complete(tmp_path):
    one_min = flat_bars(800)
    del one_min[652:654]                       # agrégat 18:50 incomplet (3 minutes sur 5)
    bars = resample(one_min, 5)
    cfg = Config(mode="sim")
    cfg.loop.decision_interval_seconds = 300
    broker = ReplayBroker(cfg, bars, bar_minutes=5, source_minutes=one_min)
    seen = []

    class Spy:
        def decide(self, market, position):
            seen.append((broker.now, [b.time for b in broker.complete_bars("EURUSD")]))
            return hold("espion"), None

    j = Journal(str(tmp_path / "j.sqlite"), clock=lambda: broker.now)
    eng = Engine(cfg, broker, backtest.ReplayDecider(Spy(), broker, j, 1.0), j, clock=lambda: broker.now,
                 publish_status=False)
    asyncio.run(eng.run())
    partial_close = datetime(2026, 12, 1, 18, 55, tzinfo=timezone.utc)
    rows = j.db.execute("SELECT ts, reasoning FROM decisions").fetchall()
    assert (partial_close.isoformat(timespec="seconds"), "bougie incomplète : pas de signal") in rows
    assert seen and all(now != partial_close for now, _ in seen)
    assert all("2026-12-01T18:50:00+00:00" not in times for _, times in seen)   # jamais présentée comme complète
    assert any(now > partial_close for now, _ in seen)

def test_open_position_uses_partial_extremes_and_reports_unobserved():
    one_min = flat_bars(140)
    one_min[132] = Bar(one_min[132].time, 1.08, 1.0801, 1.0770, 1.08)   # minute observée sous le stop
    del one_min[133:135]                                                  # deux minutes non observées
    bars = resample(one_min, 5)
    cfg = Config(mode="sim")
    b = ReplayBroker(cfg, bars, bar_minutes=5, warmup=26, source_minutes=one_min, fee_eur=0)
    b.pos["EURUSD"] = {"units": 10000, "entry": 1.08, "sl": 1.078, "tp": 1.083}
    b.step(1)
    assert b.trades and b.trades[0]["why"] == "stop"     # l'extrême de l'agrégat incomplet compte
    assert b.unobserved_while_open == ["2026-12-01T10:10:00+00:00"]


def test_random_reference_parameters():
    d = RandomDecider(3, reward_risk=2.6)
    acts = [d.decide({}, {"units": 0})[0] for _ in range(50)]
    assert {a.take_profit_pips for a in acts if a.action in ("BUY", "SELL")} == {52.0}
    d = RandomDecider(3, close_prob=0.0)
    assert all(d.decide({}, {"units": 1000})[0].action == "HOLD" for _ in range(200))
    # valeurs par défaut : suite aléatoire inchangée
    a, b = RandomDecider(7), RandomDecider(7, stop_pips=20, reward_risk=1.5, close_prob=0.1)
    assert [a.decide({}, {"units": 0})[0].action for _ in range(100)] == [b.decide({}, {"units": 0})[0].action for _ in range(100)]
