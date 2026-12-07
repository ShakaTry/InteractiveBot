"""Reprise r3 du moteur de replay : garde payante sur le vrai chemin CLI (fils), borne garantie,
préchauffage disponible, fin de CSV, minutes uniques, accès au décideur enveloppé."""
import asyncio
import json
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
from bot.config import AiCfg, Config
from bot.decision import ClaudeDecider, RandomDecider, hold
from bot.features import Bar, summarize
from bot.journal import Journal
from bot.replay import ReplayBroker, partial_aggregates, resample

T0 = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)


def flat_bars(n, start=T0, step_min=1, price=1.08):
    return [Bar((start + timedelta(minutes=i * step_min)).isoformat(), price, price + 0.0001, price - 0.0001, price)
            for i in range(n)]


def write_csv(path, bars):
    with path.open("w", encoding="utf-8") as f:
        f.write("time,open,high,low,close\n")
        for b in bars:
            f.write(f"{b.time},{b.open},{b.high},{b.low},{b.close}\n")


# ---------------------------------------------------------------- vrai chemin CLI, faux client Claude
class FakeAnthropic:
    """Remplace anthropic.Anthropic : aucune requête réseau ; compte les appels."""
    calls = 0

    def __init__(self, *a, **k):
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self.create))

    def create(self, **kwargs):
        FakeAnthropic.calls += 1
        text = json.dumps({"action": "HOLD", "confidence": 0.2, "stop_loss_pips": 0, "take_profit_pips": 0,
                           "reasoning": "faux client"})
        usage = SimpleNamespace(input_tokens=1500, output_tokens=60, cache_read_input_tokens=0,
                                cache_creation_input_tokens=0)
        return SimpleNamespace(usage=usage, model="faux", stop_reason="end_turn",
                               content=[SimpleNamespace(type="text", text=text)])


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setattr(decision_mod.anthropic, "Anthropic", FakeAnthropic)
    FakeAnthropic.calls = 0
    write_csv(tmp_path / "b.csv", flat_bars(135))
    (tmp_path / "c.yaml").write_text("market:\n  bar_size: 1 min\nloop:\n  decision_interval_seconds: 60\n",
                                     encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    def run(max_cost):
        db = tmp_path / f"r{max_cost}.sqlite"
        monkeypatch.setattr(sys, "argv", ["backtest.py", "--config", "c.yaml", "--csv", "b.csv", "--ai",
                                          "--max-cost", str(max_cost), "--bar-minutes", "1", "--db", str(db)])
        backtest.main()
        c = sqlite3.connect(db)
        return (c.execute("SELECT kind, detail FROM events WHERE kind = 'error'").fetchall(),
                c.execute("SELECT COUNT(*) FROM decisions").fetchone()[0],
                c.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM api_costs").fetchone()[0],
                [r[0] for r in c.execute("SELECT reasoning FROM decisions")])
    return run


def test_cli_ai_path_calls_claude_within_cap_without_sqlite_errors(cli):
    errors, n_dec, spent, _ = cli(1.0)
    assert errors == []
    assert FakeAnthropic.calls >= 1 and n_dec >= FakeAnthropic.calls
    assert 0 < spent <= 1.0


def test_cli_ai_path_zero_cap_records_holds_and_no_call(cli):
    errors, n_dec, spent, reasons = cli(0)
    assert errors == [] and FakeAnthropic.calls == 0 and spent == 0
    assert n_dec > 0 and all(r.startswith("plafond IA du backtest") for r in reasons)


# ---------------------------------------------------------------- borne garantie
def market():
    return summarize("EURUSD", flat_bars(576, step_min=5), 1.0799, 1.0801, 0.0001, "5 mins")


def test_bound_uses_highest_billable_input_rate():
    ai = AiCfg(price_input_per_mtok=4, price_output_per_mtok=20, price_cache_read_per_mtok=100)
    pos = {"units": 0, "minutes_held": 0}
    bound = backtest.claude_call_bound(ai)(market(), pos)
    n_in = backtest.input_token_estimate(market(), pos)
    worst = 0.0
    for read, write in ((n_in, 0), (0, n_in), (0, 0)):
        u = SimpleNamespace(input_tokens=n_in - read - write, cache_read_input_tokens=read,
                            cache_creation_input_tokens=write, output_tokens=ai.max_tokens)
        worst = max(worst, ClaudeDecider._cost(SimpleNamespace(cfg=ai), u))
    assert worst <= bound


@pytest.mark.parametrize("field,value", [("price_input_per_mtok", math.nan), ("price_output_per_mtok", -1.0),
                                         ("price_cache_read_per_mtok", math.inf), ("max_tokens", 0)])
def test_bound_rejects_invalid_prices(field, value):
    ai = AiCfg()
    setattr(ai, field, value)
    with pytest.raises(ValueError):
        backtest.claude_call_bound(ai)


def test_cost_above_bound_stops_paid_calls(tmp_path):
    from bot.decision import Usage
    j = Journal(str(tmp_path / "c.sqlite"))

    class Over:
        calls = 0

        def decide(self, m, p):
            Over.calls += 1
            return hold("trop cher"), Usage(0, 0, 0, 0, 0.5, "faux")

    broker = SimpleNamespace(last_bar_partial=lambda: False)
    d = backtest.ReplayDecider(Over(), broker, j, 10.0, call_bound=lambda m, p: 0.1)
    d.decide({}, {})
    dec, _ = d.decide({}, {})
    assert Over.calls == 1 and "borne dépassée" in dec.reasoning


# ---------------------------------------------------------------- préchauffage et fin de CSV
def test_days_warmup_uses_available_bars(tmp_path, monkeypatch):
    """40 bougies de 5 min avant la fenêtre suffisent : 1re décision à la 1re clôture de la fenêtre (09:25)."""
    mon = datetime(2026, 11, 30, 6, tzinfo=timezone.utc)
    wed = datetime(2026, 12, 2, 9, 20, tzinfo=timezone.utc)
    write_csv(tmp_path / "b.csv", flat_bars(200, start=mon) + flat_bars(160, start=wed))
    (tmp_path / "c.yaml").write_text("market:\n  bar_size: 5 mins\nloop:\n  decision_interval_seconds: 300\n",
                                     encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["backtest.py", "--config", "c.yaml", "--csv", "b.csv", "--days", "1",
                                      "--db", "r.sqlite"])
    backtest.main()
    ts = [r[0] for r in sqlite3.connect(tmp_path / "r.sqlite").execute("SELECT ts FROM decisions ORDER BY rowid")]
    assert ts[0] == "2026-12-02T09:25:00+00:00"


def test_sleep_at_end_of_csv_finishes_without_new_cycle():
    cfg = Config(mode="sim")
    b = ReplayBroker(cfg, flat_bars(130, step_min=5), bar_minutes=5, warmup=129)
    before = b.now
    asyncio.run(b.sleep(420))               # une seule clôture restante (+300 s) : échéance jamais atteinte
    assert b.finished and b.now - before == timedelta(seconds=300)


# ---------------------------------------------------------------- minutes uniques
def test_partial_counts_unique_minutes():
    one = [b for i, b in enumerate(flat_bars(5)) if i != 2]
    one.insert(2, one[1])                    # 00, 01, 01, 03, 04 : la 02 manque
    assert partial_aggregates(one, 5) == [T0.isoformat()]


def test_duplicate_minutes_are_dropped():
    from bot.replay import dedupe_minutes
    one = flat_bars(5)
    dup = Bar(one[1].time, 9.0, 9.0, 9.0, 9.0)
    clean, n = dedupe_minutes(one[:2] + [dup] + one[2:])
    assert n == 1 and len(clean) == 5 and clean[1].open == 1.08     # la 1re occurrence est gardée
    assert resample(clean, 5)[0].high == pytest.approx(1.0801)


# ---------------------------------------------------------------- décideur enveloppé
def test_wrapped_decider_exposes_inner():
    from bot.decision import unwrap_decider
    inner = RandomDecider(4, reward_risk=2.6)
    d = backtest.ReplayDecider(inner, SimpleNamespace(last_bar_partial=lambda: False), None, 0.0)
    assert d.inner is inner and unwrap_decider(d) is inner and unwrap_decider(inner) is inner
    assert isinstance(unwrap_decider(d), RandomDecider)
    assert d.take_profit_pips == 52.0           # attributs délégués au décideur enveloppé
