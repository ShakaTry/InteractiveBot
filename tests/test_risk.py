import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.config import Config, RiskCfg  # noqa: E402
from bot.decision import Decision, hold, parse_decision  # noqa: E402
from bot.risk import AccountState, RiskManager  # noqa: E402

ACCT = AccountState(equity_eur=1000, day_start_equity_eur=1000, trades_today=0, open_positions=0)
KW = dict(bid=1.08000, ask=1.08008, pip=0.0001, tick=0.00005, quote_to_eur=1 / 1.08, base_to_eur=1.0)


def buy(conf=0.8, sl=10, tp=100):  # objectif assez lointain pour passer le filtre net de frais
    return Decision(action="BUY", confidence=conf, stop_loss_pips=sl, take_profit_pips=tp, reasoning="t")


def test_sizing_respects_risk_per_trade():
    plan, why = RiskManager(RiskCfg()).plan(buy(), ACCT, **KW)
    assert why == "ok"
    assert plan.risk_eur <= 1000 * 0.5 / 100 + 0.01   # 5 EUR max
    assert plan.stop_loss < plan.entry_limit < plan.take_profit


def test_leverage_cap():
    plan, _ = RiskManager(RiskCfg(max_leverage=1, risk_per_trade_pct=2, min_stop_pips=1, round_trip_fee_eur=0)).plan(buy(sl=1, tp=2), ACCT, **KW)
    assert plan.notional_eur <= 1000


def test_rejections():
    rm = RiskManager(RiskCfg())
    assert rm.plan(buy(conf=0.3), ACCT, **KW)[0] is None
    assert rm.plan(buy(sl=100, tp=200), ACCT, **KW)[0] is None
    assert rm.plan(buy(sl=10, tp=5), ACCT, **KW)[0] is None
    assert rm.plan(hold("x"), ACCT, **KW)[0] is None
    wide = dict(KW, ask=1.08050)
    assert rm.plan(buy(), ACCT, **wide)[0] is None
    lost = AccountState(975, 1000, 0, 0)
    assert rm.plan(buy(), lost, **KW)[1] == "perte journalière max atteinte"
    busy = AccountState(1000, 1000, 10, 0)
    assert rm.plan(buy(), busy, **KW)[0] is None


def test_sell_bracket_direction():
    d = Decision(action="SELL", confidence=0.9, stop_loss_pips=10, take_profit_pips=100, reasoning="t")
    plan, _ = RiskManager(RiskCfg()).plan(d, ACCT, **KW)
    assert plan.take_profit < plan.entry_limit < plan.stop_loss


def test_nonpositive_day_start_blocks_entries():
    rm = RiskManager(RiskCfg())
    for opening_balance in (0, -100):
        account = AccountState(1000, opening_balance, 0, 0)
        plan, reason = rm.plan(buy(), account, **KW)
        assert plan is None
        assert reason == "capital de début de journée invalide"


def test_zero_balance_simulated_cycle(tmp_path, monkeypatch):
    from unittest.mock import Mock

    from bot.broker import SimBroker
    from bot.engine import Engine
    from bot.journal import Journal

    monkeypatch.chdir(tmp_path)
    cfg = Config(risk=RiskCfg(sizing_capital_eur=None))
    broker = SimBroker(cfg, start_equity=0)
    journal = Journal(":memory:")
    decider = Mock()
    decider.decide.return_value = (buy(), None)
    engine = Engine(cfg, broker, decider, journal, clock=lambda: broker.now)
    try:
        assert asyncio.run(engine.cycle())
        assert not broker.pos
        assert journal.db.execute("SELECT verdict FROM decisions").fetchall() == [
            ("capital de début de journée invalide",)
        ]
    finally:
        journal.db.close()


def test_parse_decision_invalid_is_hold():
    assert parse_decision("pas du json").action == "HOLD"
    ok = json.dumps({"action": "SELL", "confidence": 0.7, "stop_loss_pips": 8, "take_profit_pips": 12, "reasoning": "r"})
    assert parse_decision(ok).action == "SELL"


def test_live_mode_blocked(tmp_path):
    from bot.config import load_config
    p = tmp_path / "c.yaml"
    p.write_text("mode: live\n")
    try:
        load_config(p)
        raise AssertionError("le mode live aurait dû être bloqué")
    except SystemExit:
        pass


def test_sim_end_to_end(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from bot.broker import SimBroker
    from bot.decision import RandomDecider
    from bot.engine import Engine
    from bot.journal import Journal

    cfg = Config(mode="sim")
    cfg.risk.round_trip_fee_eur = 0  # mécanique seulement ; frais et filtre net : test_audit_frais_perte_globale
    broker = SimBroker(cfg)
    eng = Engine(cfg, broker, RandomDecider(), Journal(str(tmp_path / "j.sqlite")), clock=lambda: broker.now)
    asyncio.run(eng.run(max_cycles=300))
    assert broker.trades, "le simulateur aurait dû faire des trades"
    # perte d'une journée jamais bien au-delà de la limite (2 %) + un trade
    assert eng.trades_today <= cfg.risk.max_trades_per_day


def test_kill_switch(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from bot.broker import SimBroker
    from bot.decision import RandomDecider
    from bot.engine import Engine
    from bot.journal import Journal

    (tmp_path / "STOP.txt").write_text("stop")
    cfg = Config(mode="sim")
    cfg.risk.round_trip_fee_eur = 0  # mécanique seulement ; frais et filtre net : test_audit_frais_perte_globale
    broker = SimBroker(cfg)
    eng = Engine(cfg, broker, RandomDecider(), Journal(str(tmp_path / "j.sqlite")), clock=lambda: broker.now)
    asyncio.run(eng.run(max_cycles=5))
    assert eng.halted and not broker.pos


def test_replay_runs_to_end(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from datetime import datetime, timedelta, timezone
    from bot.decision import RandomDecider
    from bot.engine import Engine
    from bot.features import Bar
    from bot.journal import Journal
    from bot.replay import ReplayBroker

    t0, bars, p = datetime(2026, 12, 1, tzinfo=timezone.utc), [], 1.08
    for i in range(600):
        p += (0.0001 if (i // 30) % 2 else -0.0001)
        bars.append(Bar((t0 + timedelta(minutes=i)).isoformat(), p, p + 0.0002, p - 0.0002, p))
    cfg = Config(mode="sim")
    broker = ReplayBroker(cfg, bars)
    eng = Engine(cfg, broker, RandomDecider(), Journal(str(tmp_path / "b.sqlite")), clock=lambda: broker.now)
    asyncio.run(eng.run())
    assert broker.finished and not broker.pos

def test_sizing_capital_caps_paper_equity(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    from bot.broker import SimBroker
    from bot.decision import RandomDecider
    from bot.engine import Engine
    from bot.journal import Journal

    cfg = Config(mode="sim")
    cfg.risk.round_trip_fee_eur = 0  # mécanique seulement ; frais et filtre net : test_audit_frais_perte_globale
    broker = SimBroker(cfg, start_equity=100_000)
    eng = Engine(cfg, broker, RandomDecider(), Journal(str(tmp_path / "j.sqlite")), clock=lambda: broker.now)
    asyncio.run(eng.run(max_cycles=200))
    assert eng.day_start_equity == 1000
    import sqlite3
    risks = [r[0] for r in sqlite3.connect(tmp_path / "j.sqlite").execute("SELECT risk_eur FROM orders")]
    assert risks and max(risks) <= 5.5  # 0,5 % de ~1000 EUR (+ gains du jour), pas de 100 000
