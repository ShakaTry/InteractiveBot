import asyncio
import csv
import json
import os
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backtest
from bot.broker import IbkrBroker
from bot.config import Config, RiskCfg
from bot.decision import ClaudeDecider, Decision, unwrap_decider
from bot.engine import Engine
from bot.features import Bar
from bot.journal import Journal
from bot.replay import ReplayBroker
from bot.risk import AccountState, RiskManager


PRICES = dict(bid=1.07997, ask=1.08003, pip=0.0001, tick=0.00005,
              quote_to_eur=1 / 1.08, base_to_eur=1.0)
ACCOUNT = AccountState(1000, 1000, 0, 0)


def closed_bar(opening, close=1.08):
    return Bar(opening.isoformat(), 1.08, max(1.0801, close), min(1.0799, close), close)


def capture_prompt(risk, fee):
    risk = risk.model_copy(update={"round_trip_fee_eur": fee})
    cfg = Config(risk=risk)
    bars = [Bar("2026-12-01T10:00:00+00:00", 1.08, 1.0801, 1.0799, 1.08)] * 31
    broker = ReplayBroker(cfg, bars, fee_eur=fee)
    decider = ClaudeDecider.__new__(ClaudeDecider)
    decider.cfg = cfg.ai
    decider.client = Mock()
    decider.client.beta.messages.create.return_value = SimpleNamespace(
        stop_reason="refusal", model="test", usage=SimpleNamespace(input_tokens=10, output_tokens=2),
    )
    journal = Journal(":memory:", clock=lambda: broker.now)
    with closing(journal.db):
        wrapped = backtest.ReplayDecider(decider, broker, journal, 5, backtest.claude_call_bound(cfg.ai))
        engine = Engine(cfg, broker, wrapped, journal, clock=lambda: broker.now, publish_status=False)
        asyncio.run(engine.handle_symbol("EURUSD", ACCOUNT))
    decider.client.beta.messages.create.assert_called_once()
    return decider.client.beta.messages.create.call_args.kwargs


@pytest.mark.parametrize(
    "risk, fee, expected_budget, expected_target",
    [
        (RiskCfg(risk_per_trade_pct=1, min_confidence=0.65), 3.8, 10.0, 51.0),
        (RiskCfg(risk_per_trade_pct=2, min_confidence=0.72, min_reward_risk=1.5,
                 stop_slippage_pips=1), 0.0, 20.0, 31.5),
    ],
)
def test_prompt_discloses_effective_terms(risk, fee, expected_budget, expected_target):
    request = capture_prompt(risk, fee)
    system = request["system"][0]["text"]
    assert "Une proposition sous le minimum applicable sera refusée" in system
    assert "ATTENDRE (HOLD)" in system
    terms = json.loads(request["messages"][0]["content"])["market"]["trade_terms"]
    assert terms["round_trip_fee_eur"] == fee
    assert terms["risk_budget_eur"] == expected_budget
    assert terms["min_confidence"] == risk.min_confidence
    assert terms["min_net_reward_risk"] == risk.min_reward_risk
    assert terms["reference_stop_pips"] == 20
    assert terms["minimum_by_action_at_reference_stop"] == {
        side: {"target_pips": expected_target, "target_stop_ratio": expected_target / 20}
        for side in ("BUY", "SELL")
    }


def test_terms_account_for_loss_limits_and_leverage():
    risk = RiskCfg(risk_per_trade_pct=1, max_leverage=1)
    manager = RiskManager(risk)
    assert manager.risk_budget_eur(AccountState(985, 1000, 0, 0)) == 5
    terms_limited = manager.opening_terms(AccountState(985, 1000, 0, 0, global_room_eur=2), 20, **PRICES)
    assert terms_limited["risk_budget_eur"] == 2
    assert terms_limited["minimum_by_action_at_reference_stop"]["BUY"]["target_pips"] is None
    terms = manager.opening_terms(ACCOUNT, 20, **PRICES)
    assert terms["minimum_by_action_at_reference_stop"]["BUY"]["target_pips"] == 114.5


def test_reference_stop_stays_fixed_outside_allowed_bounds():
    risk = RiskCfg(risk_per_trade_pct=1, min_stop_pips=25)
    terms = RiskManager(risk).opening_terms(ACCOUNT, 20, **PRICES)
    assert terms["reference_stop_pips"] == 20
    assert all(side["target_pips"] is None for side in terms["minimum_by_action_at_reference_stop"].values())


@pytest.mark.parametrize(
    "close, units, count, fee, expected",
    [
        (1.080101, 0, 20, 3.8, "BUY"),  # cassure plus petite que l'arrondi du résumé IA
        (1.079899, 0, 20, 3.8, "SELL"),
        (1.08010, 0, 20, 3.8, "HOLD"),  # égalité et mèche hors du canal
        (1.07990, 0, 20, 3.8, "HOLD"),
        (1.08011, 1, 20, 3.8, "HOLD"),
        (1.08011, 0, 19, 3.8, "HOLD"),
        (1.08011, 0, 20, 10.0, "HOLD"),
    ],
)
def test_breakout_is_deterministic(close, units, count, fee, expected):
    from bot.decision import BreakoutDecider
    from bot.features import previous_20_bar_range

    flat = Bar("", 1.08, 1.0801, 1.0799, 1.08)
    signal = Bar("", 1.08, 1.081, 1.079, close)
    bars = [flat] * count + [signal]
    if count == 20:
        bars.insert(0, Bar("", 1.08, 1.081, 1.079, 1.08))  # hors fenêtre
    risk = RiskManager(RiskCfg(risk_per_trade_pct=1, round_trip_fee_eur=fee))
    terms = risk.opening_terms(ACCOUNT, 20, **PRICES)
    market = dict(last_close=signal.close, previous_20_bar_range=previous_20_bar_range(bars), trade_terms=terms)
    decider = BreakoutDecider()
    decision, usage = decider.decide(market, {"units": units})
    assert (decision, usage) == decider.decide(market, {"units": units})
    assert usage is None
    assert decision.action == expected
    if expected in ("BUY", "SELL"):
        assert decision.stop_loss_pips == 20
        assert decision.take_profit_pips == 51.0


def write_breakout_scenario(directory):
    (directory / "scenario.yaml").write_text(
        "mode: sim\nloop:\n  decision_interval_seconds: 300\nrisk:\n  risk_per_trade_pct: 1\n",
        encoding="utf-8",
    )
    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    with (directory / "bars.csv").open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["time", "open", "high", "low", "close"])
        price = 108000
        for i in range(300):
            close = price + (20 if (i // 60) % 2 == 0 else -20)
            levels = (price, max(price, close) + 4, min(price, close) - 4, close)
            writer.writerow([(start + timedelta(minutes=i)).isoformat(), *(f"{v / 100000:.5f}" for v in levels)])
            price = close


def test_backtest_breakout_uses_scenario_fees_at_zero_ai_budget(tmp_path, monkeypatch, capsys):
    write_breakout_scenario(tmp_path)
    db_path = tmp_path / "breakout.sqlite"
    monkeypatch.setattr("bot.decision.anthropic.Anthropic", Mock(side_effect=AssertionError("appel IA")))
    monkeypatch.setattr(sys, "argv", [
        "backtest.py", "--breakout", "--max-cost", "0", "--fee", "0",
        "--config", str(tmp_path / "scenario.yaml"), "--csv", str(tmp_path / "bars.csv"),
        "--db", str(db_path),
    ])
    backtest.main()
    output = capsys.readouterr().out
    assert "cassure de 20 bougies" in output
    assert "Coût IA         : 0.00 $" in output
    with closing(sqlite3.connect(db_path)) as db:
        assert db.execute("SELECT COUNT(*) FROM api_costs").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] > 0
        market = json.loads(db.execute("SELECT market FROM decisions WHERE action IN ('BUY', 'SELL')").fetchone()[0])
        assert market["trade_terms"]["round_trip_fee_eur"] == 0


@pytest.mark.parametrize("action, stop, target, expected", [
    ("BUY", 5, 28.625, "HOLD"),
    ("BUY", 20, 114, "HOLD"),
    ("BUY", 20, 114.5, "BUY"),
    ("CLOSE", 0, 0, "CLOSE"),
])
def test_claude_enforces_opening_stop_and_target(action, stop, target, expected):
    cfg = Config(risk=RiskCfg(risk_per_trade_pct=1, max_leverage=1))
    terms = RiskManager(cfg.risk).opening_terms(ACCOUNT, 20, **PRICES)
    decider = ClaudeDecider.__new__(ClaudeDecider)
    decider.cfg = cfg.ai
    result = dict(action=action, confidence=0.8, stop_loss_pips=stop, take_profit_pips=target, reasoning="test")
    decider.client = Mock()
    decider.client.beta.messages.create.return_value = SimpleNamespace(
        stop_reason="end_turn", model="test", usage=SimpleNamespace(input_tokens=10, output_tokens=2),
        content=[SimpleNamespace(type="text", text=json.dumps(result))],
    )
    market, units = ({}, 1000) if action == "CLOSE" else ({"trade_terms": terms}, 0)
    decision, usage = decider.decide(market, {"units": units})
    assert decision.action == expected
    assert usage is not None


@pytest.mark.parametrize("cfg, account", [
    (RiskCfg(risk_per_trade_pct=1), ACCOUNT),
    (RiskCfg(risk_per_trade_pct=1, max_leverage=1), ACCOUNT),
    (RiskCfg(risk_per_trade_pct=1, stop_slippage_pips=2), AccountState(990, 1000, 0, 0, 5)),
    (RiskCfg(risk_per_trade_pct=1, round_trip_fee_eur=0), AccountState(990, 1000, 0, 0, 5)),
    (RiskCfg(risk_per_trade_pct=1, round_trip_fee_eur=0), AccountState(10_000_000, 10_000_000, 0, 0)),
])
@pytest.mark.parametrize("tick", [0.00001, 0.00005, 0.00007])
def test_preview_matches_order_plan(cfg, account, tick):
    risk = RiskManager(cfg)
    prices = dict(PRICES, tick=tick)
    terms = risk.opening_terms(account, 20, **prices)
    for action, minimum in terms["minimum_by_action_at_reference_stop"].items():
        target = minimum["target_pips"]
        decision = Decision(action=action, confidence=cfg.min_confidence, stop_loss_pips=20,
                            take_profit_pips=target, reasoning="test")
        plan, reason = risk.plan(decision, account, **prices)
        assert plan is not None, reason
        assert plan.risk_eur <= terms["risk_budget_eur"]
        below = decision.model_copy(update={"take_profit_pips": target - tick / prices["pip"]})
        assert risk.plan(below, account, **prices)[0] is None


@pytest.mark.parametrize("action", ["BUY", "SELL"])
def test_zero_ratio_and_fees_still_require_a_quoted_tick(action):
    risk = RiskManager(RiskCfg(risk_per_trade_pct=1, min_reward_risk=0, round_trip_fee_eur=0))
    terms = risk.opening_terms(ACCOUNT, 20, **PRICES)
    target = terms["minimum_by_action_at_reference_stop"][action]["target_pips"]
    assert target == PRICES["tick"] / PRICES["pip"]
    decision = Decision(action=action, confidence=0.65, stop_loss_pips=20, take_profit_pips=target, reasoning="test")
    plan, reason = risk.plan(decision, ACCOUNT, **PRICES)
    assert plan is not None, reason
    assert abs(plan.take_profit - plan.entry_limit) == pytest.approx(PRICES["tick"])
    assert risk.plan(decision.model_copy(update={"take_profit_pips": 0}), ACCOUNT, **PRICES)[0] is None


@pytest.mark.parametrize("refusal, expected_reason", [
    ("risk", "objectif net de frais insuffisant"),
    ("broker", "refus du courtier"),
    ("stop", "kill switch"),
])
def test_breakout_reports_late_refusal(refusal, expected_reason, tmp_path, monkeypatch, capsys):
    from bot.decision import BreakoutDecider

    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    bars = [closed_bar(start + timedelta(minutes=i)) for i in range(31)]
    bars[-2] = closed_bar(start + timedelta(minutes=29), 1.0802)
    stop_file = tmp_path / "STOP.txt"
    cfg = Config(risk=RiskCfg(risk_per_trade_pct=1, sizing_capital_eur=None, kill_switch_file=str(stop_file)))
    broker = ReplayBroker(cfg, bars)
    broker.equity_eur = AsyncMock(side_effect=[1000, 1000, 998])
    if refusal == "broker":
        broker.place_bracket = AsyncMock(return_value=False)
    journal = Journal(":memory:", clock=lambda: broker.now)
    if refusal == "stop":
        write_decision = journal.decision

        def write_then_stop(*args):
            write_decision(*args)
            stop_file.touch()

        monkeypatch.setattr(journal, "decision", write_then_stop)

    def report(now, symbol, action, plan, verdict):
        backtest.print_target_gain(now, symbol, action, plan, verdict, fee_eur=broker.fee_eur)

    with closing(journal.db):
        engine = Engine(cfg, broker, BreakoutDecider(), journal, clock=lambda: broker.now,
                        publish_status=False, on_intent=report)
        asyncio.run(engine.cycle())
        assert journal.db.execute("SELECT action, verdict FROM decisions").fetchall() == [("BUY", "ok")]
        assert journal.db.execute("SELECT COUNT(*) FROM orders").fetchone() == (0,)
        blocked = journal.db.execute("SELECT detail FROM events WHERE kind='order_blocked'").fetchall()
        assert len(blocked) == 1 and expected_reason in blocked[0][0]
    assert broker.equity_eur.await_count == (3 if refusal == "risk" else 2)
    assert not broker.pos
    output = capsys.readouterr().out
    assert "montant indéterminé" in output and expected_reason in output
    assert "brut" not in output


@pytest.mark.parametrize("seconds, expected", [(299, [1.08]), (300, [1.08, 1.084])])
def test_paper_bars_exclude_open_candle(monkeypatch, seconds, expected):
    start = datetime(2026, 12, 1, 9, 25, tzinfo=timezone.utc)

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return (start + timedelta(seconds=seconds)).astimezone(tz)

    monkeypatch.setattr("bot.broker.datetime", FrozenClock)
    broker = IbkrBroker.__new__(IbkrBroker)
    broker.cfg = Config(market={"bar_size": "5 mins"})
    broker._contract = AsyncMock(return_value=object())
    raw = [
        SimpleNamespace(date=opening, open=1.08, high=close, low=1.0799, close=close)
        for opening, close in [(start - timedelta(minutes=5), 1.08), (start, 1.084)]
    ]
    broker.ib = SimpleNamespace(reqHistoricalDataAsync=AsyncMock(return_value=raw))

    assert [bar.close for bar in asyncio.run(broker.bars("EURUSD"))] == expected


def test_unwrap_decider_only_uses_explicit_inner():
    inner = Mock()
    wrapped = backtest.ReplayDecider(backtest.ReplayDecider(inner, None, None, 0), None, None, 0)
    assert unwrap_decider(wrapped) is inner


def test_breakout_replay_uses_closed_signal_and_keeps_partial_stop(tmp_path, monkeypatch, capsys):
    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    csv_path = tmp_path / "bars.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["time", "open", "high", "low", "close"])
        for minute in range(605):
            if minute == 120:
                continue
            # 09:04 : pic dans une fenêtre partielle, ignoré dans l'historique du signal.
            # 16:59 : la cassure est connue à 17:00. À 17:00 le stop est touché
            # dans l'agrégat partiel suivant (17:04 est encore ouverte à l'acquisition).
            close = {124: 1.09, 599: 1.0802, 603: 1.077, 604: 1.3}.get(minute, 1.08)
            bar = closed_bar(start + timedelta(minutes=minute), close)
            if minute == 600:
                bar.low = 1.077
            writer.writerow([bar.time, bar.open, bar.high, bar.low, bar.close])
    config = tmp_path / "scenario.yaml"
    config.write_text("mode: sim\nloop:\n  decision_interval_seconds: 300\n", encoding="utf-8")
    db_path = tmp_path / "breakout.sqlite"
    monkeypatch.setattr(sys, "argv", [
        "backtest.py", "--breakout", "--max-cost", "0", "--fee", "0", "--bar-minutes", "5",
        "--acquired-at", "2026-12-01T17:04:15Z",
        "--config", str(config), "--csv", str(csv_path), "--db", str(db_path),
    ])
    backtest.main()
    with closing(sqlite3.connect(db_path)) as db:
        orders = db.execute("SELECT ts, action FROM orders").fetchall()
        assert orders == [("2026-12-01T17:00:00+00:00", "BUY")]
        market = db.execute("SELECT market FROM decisions WHERE action='BUY'").fetchone()[0]
        assert json.loads(market)["range_all_bars_pips"]["high"] == 0
        partial = db.execute("SELECT action, reasoning FROM decisions WHERE ts='2026-12-01T17:05:00+00:00'").fetchone()
        assert partial == ("HOLD", "bougie incomplète : pas de signal")
    trades = json.loads(db_path.with_suffix(".trades.json").read_text(encoding="utf-8"))
    assert [(trade["time"], trade["why"]) for trade in trades] == [("2026-12-01T17:05:00+00:00", "stop")]
    output = capsys.readouterr().out
    assert "2 bougie(s) de 5 min incomplète(s)" in output
    assert "1 intervalle(s) avec position ouverte" in output



# ---------------------------------------------------------------------- borne d'acquisition des CSV externes
def acquisition_case(tmp_path, monkeypatch, bar_minutes, now_offset=timedelta(days=1)):
    """CSV dont la dernière minute (`current`) franchit le canal de 20 bougies. Retourne (csv, current, horloge)."""
    start = datetime(2026, 12, 7, 9 if bar_minutes == 1 else 1, tzinfo=timezone.utc)
    current = start + timedelta(minutes=121 * bar_minutes - 1)
    now = current + now_offset

    class FrozenClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(backtest, "datetime", FrozenClock)
    csv_path = tmp_path / "EURUSD.csv"
    with csv_path.open("w", newline="", encoding="utf-8") as file:
        writer = csv.writer(file)
        writer.writerow(["time", "open", "high", "low", "close"])
        for index in range(121 * bar_minutes):
            opening = start + timedelta(minutes=index)
            bar = closed_bar(opening, 1.09 if opening == current else 1.08)
            writer.writerow([bar.time, bar.open, bar.high, bar.low, bar.close])
    return csv_path, current


def run_cli(tmp_path, monkeypatch, csv_path, bar_minutes, *extra, use_ai=False):
    from bot.decision import hold

    config = tmp_path / "scenario.yaml"
    config.write_text("mode: sim\nloop:\n  decision_interval_seconds: 30\n", encoding="utf-8")
    db_path = tmp_path / f"acquisition-{len(list(tmp_path.glob('*.sqlite')))}.sqlite"
    client = Mock()
    request = client.beta.messages.create
    request.return_value = SimpleNamespace(
        stop_reason="end_turn", model="test", usage=SimpleNamespace(input_tokens=0, output_tokens=0),
        content=[SimpleNamespace(type="text", text=hold("test").model_dump_json())],
    )
    factory = Mock(return_value=client)
    monkeypatch.setattr("bot.decision.anthropic.Anthropic", factory)
    monkeypatch.setattr(sys, "argv", [
        "backtest.py", "--ai" if use_ai else "--breakout", "--max-cost", "1" if use_ai else "0",
        "--fee", "0", "--bar-minutes", str(bar_minutes), "--config", str(config),
        "--csv", str(csv_path), "--db", str(db_path), *extra,
    ])
    backtest.main()
    with closing(sqlite3.connect(db_path)) as db:
        orders = db.execute("SELECT ts, action FROM orders").fetchall()
    return orders, factory, request


@pytest.mark.parametrize("bar_minutes, use_ai", [(1, False), (5, False), (1, True)])
def test_retouched_copy_without_attested_time_opens_nothing(bar_minutes, use_ai, tmp_path, monkeypatch, capsys):
    csv_path, current = acquisition_case(tmp_path, monkeypatch, bar_minutes)
    # Copie aux octets identiques, date de modification retouchée bien après la clôture de `current`.
    late = (current + timedelta(hours=2)).timestamp()
    os.utime(csv_path, (late, late))
    orders, factory, request = run_cli(tmp_path, monkeypatch, csv_path, bar_minutes, use_ai=use_ai)
    assert orders == []
    if use_ai:
        factory.assert_called_once()
        assert request.call_count > 0
        for call in request.call_args_list:
            assert json.loads(call.kwargs["messages"][0]["content"])["market"]["last_close"] == 1.08
    else:
        factory.assert_not_called()
    assert "dernière minute écartée : heure d'acquisition non déclarée" in capsys.readouterr().out


@pytest.mark.parametrize("bar_minutes", [1, 5])
@pytest.mark.parametrize("closed", [False, True], ids=["minute-ouverte", "minute-close"])
def test_explicit_acquired_at_bounds_minutes(bar_minutes, closed, tmp_path, monkeypatch, capsys):
    csv_path, current = acquisition_case(tmp_path, monkeypatch, bar_minutes)
    acquired = current + (timedelta(minutes=1) if closed else timedelta(seconds=15))
    orders, *_ = run_cli(tmp_path, monkeypatch, csv_path, bar_minutes, "--acquired-at", acquired.isoformat())
    out = capsys.readouterr().out
    assert "dernière minute écartée" not in out
    if closed:
        assert orders == [((current + timedelta(minutes=1)).isoformat(), "BUY")]
    else:
        assert orders == [] and "1 minute(s) non clôturée(s)" in out


@pytest.mark.parametrize("bar_minutes", [1, 5])
@pytest.mark.parametrize("closed", [False, True], ids=["minute-ouverte", "minute-close"])
def test_valid_provenance_bounds_minutes(bar_minutes, closed, tmp_path, monkeypatch, capsys):
    from bot.replay import provenance_path, write_provenance

    csv_path, current = acquisition_case(tmp_path, monkeypatch, bar_minutes)
    acquired = current + (timedelta(minutes=1) if closed else timedelta(seconds=15))
    write_provenance(csv_path, acquired, "IBKR MIDPOINT 1 min (test)", "EURUSD")
    meta = json.loads(provenance_path(csv_path).read_text(encoding="utf-8"))
    assert set(meta) == {"format", "acquired_at", "source", "symbol", "sha256"}
    assert meta["acquired_at"].endswith("Z")
    orders, *_ = run_cli(tmp_path, monkeypatch, csv_path, bar_minutes)
    out = capsys.readouterr().out
    assert "Heure d'acquisition déclarée par EURUSD.csv.meta.json" in out
    assert "dernière minute écartée" not in out
    if closed:
        assert orders == [((current + timedelta(minutes=1)).isoformat(), "BUY")]
    else:
        assert orders == [] and "1 minute(s) non clôturée(s)" in out


@pytest.mark.parametrize("tamper", ["empreinte", "csv-modifie"])
def test_provenance_with_wrong_fingerprint_is_ignored(tamper, tmp_path, monkeypatch, capsys):
    from bot.replay import provenance_path, write_provenance

    csv_path, current = acquisition_case(tmp_path, monkeypatch, 1)
    write_provenance(csv_path, current + timedelta(minutes=1), "IBKR (test)", "EURUSD")
    if tamper == "empreinte":
        meta_path = provenance_path(csv_path)
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        meta["sha256"] = "0" * 64
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
    else:  # la minute en cours a été réécrite après la provenance
        csv_path.write_bytes(csv_path.read_bytes().replace(b"1.09\r\n", b"1.091\r\n").replace(b"1.09\n", b"1.091\n"))
    orders, *_ = run_cli(tmp_path, monkeypatch, csv_path, 1)
    out = capsys.readouterr().out
    assert orders == []
    assert "provenance ignorée (EURUSD.csv.meta.json) : empreinte SHA-256 différente du CSV" in out
    assert "dernière minute écartée : heure d'acquisition non déclarée" in out


@pytest.mark.parametrize(("change", "reason"), [
    ({"symbol": "GBPUSD"}, "symbole 'GBPUSD' différent de EURUSD"),
    ({"acquired_at": "2026-12-07T11:00:15"}, "acquired_at sans fuseau"),
    ({"acquired_at": "2030-01-01T00:00:00Z"}, "acquired_at dans le futur"),
    ({"acquired_at": "hier"}, "acquired_at illisible"),
    ({"format": "autre/1"}, "format de provenance inconnu"),
    ({"source": ""}, "source manquante"),
])
def test_read_provenance_rejects_invalid_metadata(change, reason, tmp_path):
    import hashlib
    from bot.replay import PROVENANCE_FORMAT, provenance_path, read_provenance

    csv_path = tmp_path / "EURUSD.csv"
    data = b"time,open,high,low,close\n"
    csv_path.write_bytes(data)
    meta = {"format": PROVENANCE_FORMAT, "acquired_at": "2026-12-07T11:00:15Z", "source": "IBKR",
            "symbol": "EURUSD", "sha256": hashlib.sha256(data).hexdigest(), **change}
    provenance_path(csv_path).write_text(json.dumps(meta), encoding="utf-8")
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert read_provenance(csv_path, data, "EURUSD", now) == (None, reason)
    valid = {k: v for k, v in meta.items() if k not in change} | {
        k: {"format": PROVENANCE_FORMAT, "acquired_at": "2026-12-07T11:00:15Z", "source": "IBKR",
            "symbol": "EURUSD"}[k] for k in change}
    provenance_path(csv_path).write_text(json.dumps(valid), encoding="utf-8")
    assert read_provenance(csv_path, data, "EURUSD", now) == (datetime(2026, 12, 7, 11, 0, 15, tzinfo=timezone.utc), "")

# ---------------------------------------------------------------------- reprise : ordre du CSV, conversions, provenance
def test_line_moved_to_end_is_sorted_before_dropping_last_minute(tmp_path, monkeypatch, capsys):
    for bar_minutes in (1, 5):
        case = tmp_path / str(bar_minutes)
        case.mkdir()
        csv_path, current = acquisition_case(case, monkeypatch, bar_minutes)
        lines = csv_path.read_text(encoding="utf-8").splitlines(keepends=True)
        # Même contenu, 1re minute déplacée en fin de fichier : la vraie dernière minute reste `current`.
        csv_path.write_text(lines[0] + "".join(lines[2:]) + lines[1], encoding="utf-8")
        orders, *_ = run_cli(case, monkeypatch, csv_path, bar_minutes)
        assert orders == [], f"faux signal en {bar_minutes} min"
        out = capsys.readouterr().out
        assert "CSV hors ordre chronologique" in out and "dernière minute écartée" in out
        # La vraie borne à +15 s donne le même résultat.
        orders, *_ = run_cli(case, monkeypatch, csv_path, bar_minutes,
                             "--acquired-at", (current + timedelta(seconds=15)).isoformat())
        assert orders == []
        capsys.readouterr()


@pytest.mark.parametrize("rate_moves", [False, True], ids=["taux-stable", "taux-change-pendant-la-decision"])
def test_conversions_are_reread_after_the_decision(rate_moves):
    from bot.decision import ClaudeDecider

    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    cfg = Config(risk=RiskCfg(risk_per_trade_pct=1, sizing_capital_eur=None))
    broker = ReplayBroker(cfg, [closed_bar(start + timedelta(minutes=i)) for i in range(31)])
    rates = {"USD": 0.9259}
    real_to_eur = broker.to_eur

    async def to_eur(currency):
        return rates[currency] if currency in rates else await real_to_eur(currency)

    broker.to_eur = to_eur

    class MovingRateClaude(ClaudeDecider):
        def __init__(self):  # aucun client Anthropic : pas d'appel IA
            pass

        def decide(self, market, position):
            assert "trade_terms" in market  # l'aperçu a bien été calculé avant la décision
            if rate_moves:
                rates["USD"] = 0.86
            return Decision(action="BUY", confidence=0.9, stop_loss_pips=20, take_profit_pips=80,
                            reasoning="test"), None

    journal = Journal(":memory:", clock=lambda: broker.now)
    with closing(journal.db):
        engine = Engine(cfg, broker, MovingRateClaude(), journal, clock=lambda: broker.now, publish_status=False)
        asyncio.run(engine.cycle())
        verdict = journal.db.execute("SELECT verdict FROM decisions").fetchone()[0]
        orders = journal.db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    if rate_moves:  # comportement v8 : conversion incohérente refusée, aucun ordre
        assert (orders, verdict) == (0, "conversions de devises incohérentes avec le prix")
    else:
        assert (orders, verdict) == (1, "ok")


def test_provenance_declares_time_but_does_not_prove_it(tmp_path, monkeypatch, capsys):
    """Limite documentée : l'empreinte couvre les octets du CSV, pas acquired_at. Modifier seulement l'heure
    déclarée dans le JSON change la borne (0 -> 1 BUY) ; aucune heure de confiance n'est construite."""
    from bot.replay import provenance_path, write_provenance

    csv_path, current = acquisition_case(tmp_path, monkeypatch, 1)
    write_provenance(csv_path, current + timedelta(seconds=15), "IBKR (test)", "EURUSD")
    assert run_cli(tmp_path, monkeypatch, csv_path, 1)[0] == []
    meta_path = provenance_path(csv_path)
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta["acquired_at"] = (current + timedelta(minutes=1)).isoformat().replace("+00:00", "Z")
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    assert run_cli(tmp_path, monkeypatch, csv_path, 1)[0] == [((current + timedelta(minutes=1)).isoformat(), "BUY")]


# ---------------------------------------------------------------------- reprise v3
def test_offset_timestamp_inside_complete_aggregate_keeps_signal(tmp_path, monkeypatch, capsys):
    csv_path, current = acquisition_case(tmp_path, monkeypatch, 5)
    shifted = (current - timedelta(minutes=2)).isoformat()  # 11:02+00:00
    text = csv_path.read_text(encoding="utf-8")
    assert text.count(shifted) == 1
    # Même instant, même prix, autre fuseau.
    csv_path.write_text(text.replace(shifted, "2026-12-07T12:02:00+01:00"), encoding="utf-8")
    orders, *_ = run_cli(tmp_path, monkeypatch, csv_path, 5,
                         "--acquired-at", (current + timedelta(minutes=1)).isoformat())
    assert orders == [((current + timedelta(minutes=1)).isoformat(), "BUY")]
    assert "incomplète" not in capsys.readouterr().out


def claude_answering(monkeypatch, decision_json):
    client = Mock()
    client.beta.messages.create.return_value = SimpleNamespace(
        stop_reason="end_turn", model="test",
        usage=SimpleNamespace(input_tokens=1000, output_tokens=100, cache_read_input_tokens=0),
        content=[SimpleNamespace(type="text", text=decision_json)],
    )
    monkeypatch.setattr("bot.decision.anthropic.Anthropic", Mock(return_value=client))
    return client


@pytest.mark.parametrize(("answer", "expected"), [
    ('{"action":"CLOSE","confidence":0.5,"stop_loss_pips":0,"take_profit_pips":0,"reasoning":"t"}',
     ("CLOSE", "rien à fermer")),
    ('{"action":"BUY","confidence":0.9,"stop_loss_pips":20,"take_profit_pips":80,"reasoning":"t"}',
     ("HOLD", None)),
], ids=["close-comme-v8", "ouverture-refusee"])
def test_preview_failure_still_decides_like_v8(answer, expected, monkeypatch):
    from bot.decision import ClaudeDecider

    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    cfg = Config(risk=RiskCfg(risk_per_trade_pct=1, sizing_capital_eur=None))
    broker = ReplayBroker(cfg, [closed_bar(start + timedelta(minutes=i)) for i in range(31)])
    broker.min_tick = AsyncMock(side_effect=TimeoutError("cran indisponible"))
    client = claude_answering(monkeypatch, answer)
    journal = Journal(":memory:", clock=lambda: broker.now)
    with closing(journal.db):
        engine = Engine(cfg, broker, ClaudeDecider(cfg.ai), journal, clock=lambda: broker.now, publish_status=False)
        if expected[1] is None:
            # Comme en v8 : après une décision autre que CLOSE, le plan relit le cran, qui échoue encore.
            with pytest.raises(TimeoutError):
                asyncio.run(engine.cycle())
        else:
            asyncio.run(engine.cycle())
        prompt = json.loads(client.beta.messages.create.call_args.kwargs["messages"][0]["content"])["market"]
        assert "trade_terms" not in prompt  # décision prise sans aperçu, comme en v8
        assert journal.db.execute("SELECT COUNT(*) FROM api_costs").fetchone() == (1,)
        assert journal.db.execute("SELECT COUNT(*) FROM orders").fetchone() == (0,)
        rows = journal.db.execute("SELECT action, verdict FROM decisions").fetchall()
    # v8 : CLOSE « rien à fermer » journalisé avec son coût ; ouverture : aucune décision ni ordre.
    assert rows == ([expected] if expected[1] is not None else [])


def test_breakout_without_preview_holds():
    from bot.decision import BreakoutDecider

    market = {"last_close": 1.09, "previous_20_bar_range": {"high": 1.08, "low": 1.07}}
    decision, usage = BreakoutDecider().decide(market, {"units": 0})
    assert (decision.action, decision.reasoning, usage) == ("HOLD", "conditions d'ouverture indisponibles", None)

# ---------------------------------------------------------------------- reprise v4 : HOLD de la cassure journalisé
def breakout_bars(signal=True):
    start = datetime(2026, 12, 1, 7, tzinfo=timezone.utc)
    bars = [closed_bar(start + timedelta(minutes=i)) for i in range(31)]
    if signal:
        bars[-2] = closed_bar(start + timedelta(minutes=29), 1.0802)  # cassure connue à la dernière clôture
    return bars


@pytest.mark.parametrize("signal", [True, False], ids=["cassure-sans-apercu", "pas-de-cassure"])
def test_breakout_hold_is_logged_when_tick_lookup_keeps_failing(signal):
    from bot.decision import BreakoutDecider

    cfg = Config(risk=RiskCfg(risk_per_trade_pct=1, sizing_capital_eur=None))
    broker = ReplayBroker(cfg, breakout_bars(signal))
    broker.min_tick = AsyncMock(side_effect=TimeoutError("cran indisponible"))  # échec persistant
    journal = Journal(":memory:", clock=lambda: broker.now)
    with closing(journal.db):
        engine = Engine(cfg, broker, BreakoutDecider(), journal, clock=lambda: broker.now, publish_status=False)
        asyncio.run(engine.cycle())
        rows = journal.db.execute("SELECT action, verdict, reasoning FROM decisions").fetchall()
        assert journal.db.execute("SELECT COUNT(*) FROM orders").fetchone() == (0,)
        assert journal.db.execute("SELECT COUNT(*) FROM events WHERE kind='error'").fetchone() == (0,)
    reason = "conditions d'ouverture indisponibles" if signal else "aucune cassure en clôture"
    assert rows == [("HOLD", "pas d'ouverture demandée", reason)]
    assert broker.min_tick.await_count == 1  # seulement l'aperçu ; pas de seconde lecture


def test_breakout_hold_verdict_matches_risk_manager():
    from bot.decision import hold

    plan, verdict = RiskManager(RiskCfg()).plan(hold("x"), ACCOUNT, **PRICES)
    assert (plan, verdict) == (None, "pas d'ouverture demandée")


def test_non_breakout_path_unchanged_when_tick_lookup_keeps_failing():
    from bot.decision import RandomDecider

    cfg = Config(risk=RiskCfg(risk_per_trade_pct=1, sizing_capital_eur=None))
    broker = ReplayBroker(cfg, breakout_bars())
    broker.min_tick = AsyncMock(side_effect=TimeoutError("cran indisponible"))
    decider = RandomDecider(seed=1)
    decider.decide = lambda market, position: (Decision(action="HOLD", confidence=0, stop_loss_pips=0,
                                                        take_profit_pips=0, reasoning="aléatoire"), None)
    journal = Journal(":memory:", clock=lambda: broker.now)
    with closing(journal.db):
        engine = Engine(cfg, broker, decider, journal, clock=lambda: broker.now, publish_status=False)
        with pytest.raises(TimeoutError):  # comme en v8 et en v3 : relecture après la décision
            asyncio.run(engine.cycle())
        assert journal.db.execute("SELECT COUNT(*) FROM decisions").fetchone() == (0,)
