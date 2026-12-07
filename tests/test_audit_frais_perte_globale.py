"""Lot risque, second diff : frais dans la perte par trade, filtre « objectif net de frais » et perte globale
max (décisions de l'utilisateur), avec les reprises de la revue."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.broker import SimBroker  # noqa: E402
from bot.config import Config, RiskCfg  # noqa: E402
from bot.decision import Decision, hold  # noqa: E402
import bot.engine as engine_mod  # noqa: E402  (reactivate_global_halt lu au moment du test : collectable sans le diff)
from bot.engine import Engine  # noqa: E402
from bot.journal import Journal  # noqa: E402
from bot.risk import AccountState, RiskManager  # noqa: E402

EURUSD = dict(bid=1.08, ask=1.08008, pip=0.0001, tick=0.00005, quote_to_eur=1 / 1.08004, base_to_eur=1.0)
ACCT = AccountState(1000, 1000, 0, 0)
WIDE = dict(sl=20, tp=200)  # objectif assez lointain pour passer le filtre net avec 3,8 EUR de frais


def buy(sl=20, tp=30):
    return Decision(action="BUY", confidence=0.9, stop_loss_pips=sl, take_profit_pips=tp, reasoning="t")


def plan(cfg=None, acct=ACCT, d=None):
    return RiskManager(cfg or RiskCfg()).plan(d or buy(**WIDE), acct, **EURUSD)


def kinds(journal):
    return [k for (k,) in journal.db.execute("SELECT kind FROM events ORDER BY rowid")]


# ============================================================================= frais dans la perte par trade
def test_fees_are_included_in_the_loss_at_stop():
    with_fees, why = plan()
    no_fees, _ = plan(RiskCfg(round_trip_fee_eur=0))
    assert why == "ok"
    stop_loss_eur = with_fees.units * abs(with_fees.entry_limit - with_fees.stop_loss) * EURUSD["quote_to_eur"]
    assert stop_loss_eur + 3.8 <= 5.0 + 1e-9          # perte au stop + frais <= 0,5 % de 1000 EUR
    assert with_fees.risk_eur <= 5.0 and with_fees.risk_eur >= stop_loss_eur + 3.8 - 0.01
    assert with_fees.units < no_fees.units / 3          # 1,2 EUR de risque de marché au lieu de 5


def test_stop_slippage_when_modelled_is_included():
    base, _ = plan()
    slipped, why = plan(RiskCfg(stop_slippage_pips=2))
    assert why == "ok" and slipped.units < base.units
    per_unit = (abs(slipped.entry_limit - slipped.stop_loss) + 2 * 0.0001) * EURUSD["quote_to_eur"]
    assert slipped.units * per_unit + 3.8 <= 5.0 + 1e-9


def test_order_refused_when_fees_alone_exceed_budget():
    p, why = plan(RiskCfg(round_trip_fee_eur=6))
    assert p is None and why.startswith("frais aller-retour (6.00 EUR) ≥ budget de risque (5.00 EUR)")


def test_fees_exceeding_remaining_daily_budget_refused():
    p, why = plan(acct=AccountState(982, 1000, 0, 0))  # il reste 2 EUR avant -2 %, frais 3,80 EUR
    assert p is None and why.startswith("frais aller-retour")


def _sim_stop_loss(fee):
    cfg = Config()
    cfg.risk.round_trip_fee_eur = fee
    broker = SimBroker(cfg)
    broker.prices["EURUSD"] = 1.08004
    p, why = RiskManager(cfg.risk).plan(buy(**WIDE), ACCT, **EURUSD)
    assert why == "ok"
    asyncio.run(broker.place_bracket("EURUSD", p))
    broker._check_exits("EURUSD", p.entry_limit, p.stop_loss)  # stop touché
    return p, broker.trades[-1]["pnl"]


def test_simulator_charges_the_same_fee_as_the_sizing():
    for fee in (0.0, 3.8):
        p, pnl = _sim_stop_loss(fee)
        assert abs(pnl + p.risk_eur) <= 0.02, (fee, p.risk_eur, pnl)  # perte au stop = risque annoncé


# ============================================================================= filtre « objectif net de frais »
def test_net_target_filter_refuses_trade_losing_after_fees():
    p, why = plan(d=buy(20, 30))
    assert p is None
    assert why == "objectif net de frais insuffisant : gain net -2.00 EUR < 1.2 x perte nette 5.00 EUR"


def test_net_target_filter_accepts_when_net_ratio_met():
    p, why = plan()
    assert why == "ok"
    net_gain = p.units * abs(p.take_profit - p.entry_limit) * EURUSD["quote_to_eur"] - 3.8
    assert net_gain >= 1.2 * p.risk_eur
    assert plan(RiskCfg(round_trip_fee_eur=0), d=buy(20, 30))[1] == "ok"  # sans frais, 30/20 = 1,5


def test_net_target_filter_counts_stop_slippage_on_the_loss_side():
    no_fee = RiskCfg(round_trip_fee_eur=0)
    assert plan(no_fee, d=buy(20, 24))[1] == "ok"   # 24/20 = 1,2 tout juste
    p, why = plan(RiskCfg(round_trip_fee_eur=0, stop_slippage_pips=2), d=buy(20, 24))
    assert p is None and why.startswith("objectif net de frais insuffisant"), why  # 24 < 1,2 x 22


def test_net_target_filter_threshold_is_min_reward_risk():
    assert plan(RiskCfg(min_reward_risk=1.0, round_trip_fee_eur=0), d=buy(20, 20))[1] == "ok"
    assert plan(RiskCfg(min_reward_risk=2.0), d=buy(20, 300))[1] == "ok"
    assert plan(RiskCfg(min_reward_risk=2.0), d=buy(20, 200))[1].startswith("objectif net de frais")


# ============================================================================= perte globale max
def engine(broker, state, decision=None):
    decider = Mock()
    decider.decide.return_value = (decision or hold("t"), None)
    journal = Journal(":memory:")
    eng = Engine(broker.cfg, broker, decider, journal, clock=lambda: broker.now, publish_status=False,
                 state_path=state)
    return eng, decider, journal


def realized(broker, cash):
    """Résultat réalisé : le capital change ET une exécution a eu lieu (ce n'est pas un dépôt/retrait)."""
    broker.trades.append({"symbol": "EURUSD", "pnl": round(cash - broker.cash, 2), "why": "test"})
    broker.cash = cash


def next_day(broker, cash=None):
    if cash is not None:
        realized(broker, cash)
    broker.step(24 * 60)


def drawdown_scenario(tmp_path, monkeypatch, broker_cls=SimBroker):
    """1000 -> 1100 (plus haut) -> 1045 -> 989 EUR, un relevé par jour : chaque jour isolé ne perd rien,
    mais la baisse cumulée depuis le plus haut atteint -10,1 %."""
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = broker_cls(Config())
    broker.cfg.risk.kill_switch_file = str(tmp_path / "STOP.txt")
    eng, decider, journal = engine(broker, state)
    asyncio.run(eng.cycle())
    for cash in (1100, 1045):
        next_day(broker, cash)
        asyncio.run(eng.cycle())
    assert not eng.global_halt and eng.high_water == 1100
    next_day(broker, 989)
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.1, "opened": broker.now}
    broker.prices["EURUSD"] = 1.08
    decider.reset_mock()
    asyncio.run(eng.cycle())
    return broker, eng, decider, journal, state


def test_global_halt_at_minus_ten_percent_from_high_water_closes_everything(tmp_path, monkeypatch):
    broker, eng, decider, journal, _ = drawdown_scenario(tmp_path, monkeypatch)
    assert eng.global_halt
    assert not broker.pos, "tout doit être fermé"
    decider.decide.assert_not_called()
    assert "global_halt" in kinds(journal) and "emergency_stop" in kinds(journal)


class RecordingClose(SimBroker):
    """Relit l'état sur disque au moment de la liquidation."""
    seen = None

    async def close_all(self, *, reason="fermeture forcée"):
        p = Path("risk_state.json")
        RecordingClose.seen = json.loads(p.read_text(encoding="utf-8"))["global"]["halt"] if p.exists() else None
        await super().close_all(reason=reason)


def test_global_lock_written_before_first_liquidation(tmp_path, monkeypatch):
    RecordingClose.seen = None
    broker, eng, _, _, _ = drawdown_scenario(tmp_path, monkeypatch, RecordingClose)
    assert RecordingClose.seen is True, "verrou absent du disque pendant la liquidation"
    assert not broker.pos


def test_global_lock_write_failure_does_not_block_liquidation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    eng, _, journal = engine(broker, tmp_path / "risk_state.json")
    asyncio.run(eng.cycle())
    next_day(broker, 1000)
    eng.high_water = 1200  # baisse de 16,7 % depuis le plus haut
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.1, "opened": broker.now}
    monkeypatch.setattr(eng, "_save_state", Mock(side_effect=OSError("disque plein")))
    asyncio.run(eng.cycle())
    assert eng.global_halt and not broker.pos and "state_save_error" in kinds(journal)


def test_global_halt_survives_day_change_and_restart(tmp_path, monkeypatch):
    broker, eng, _, _, state = drawdown_scenario(tmp_path, monkeypatch)
    next_day(broker, 1200)  # même un rebond ne lève pas le verrou
    asyncio.run(eng.cycle())
    assert eng.global_halt
    restarted, decider, _ = engine(broker, state, buy(**WIDE))
    next_day(broker)
    asyncio.run(restarted.cycle())
    assert restarted.global_halt and not broker.pos
    decider.decide.assert_not_called()


def test_manual_reactivation_lifts_halt_from_current_capital(tmp_path, monkeypatch):
    broker, eng, _, _, state = drawdown_scenario(tmp_path, monkeypatch)
    message = engine_mod.reactivate_global_halt(state)
    assert "réactivée" in message
    assert engine_mod.reactivate_global_halt(state).startswith("Aucune perte globale")
    restarted, decider, _ = engine(broker, state, buy(**WIDE))
    assert not restarted.global_halt and restarted.high_water < 1000  # repart du capital actuel
    next_day(broker)
    asyncio.run(restarted.cycle())
    decider.decide.assert_called()
    assert broker.pos, "les ouvertures reprennent après le feu vert"


def test_daily_lock_survives_global_reactivation_the_same_day(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = SimBroker(Config())
    eng, _, journal = engine(broker, state)
    asyncio.run(eng.cycle())
    next_day(broker, 1100)
    asyncio.run(eng.cycle())               # plus haut 1100, début de journée 1100
    realized(broker, 1075)
    broker.step(15)
    asyncio.run(eng.cycle())               # -2,3 % sur la journée : verrou du jour
    assert eng.halted and not eng.global_halt
    realized(broker, 989)
    broker.step(15)
    asyncio.run(eng.cycle())               # -10,1 % depuis le plus haut : verrou global en plus
    assert eng.global_halt
    engine_mod.reactivate_global_halt(state)          # bot arrêté, feu vert manuel
    realized(broker, 1050)                 # rebond le même jour
    broker.step(15)
    restarted, decider, _ = engine(broker, state, buy(**WIDE))
    asyncio.run(restarted.cycle())
    assert not restarted.global_halt and restarted.halted
    decider.decide.assert_not_called(), "réouverture le jour même malgré la perte journalière"
    next_day(broker)
    asyncio.run(restarted.cycle())
    decider.decide.assert_called()


def test_old_state_without_global_key_is_locked_until_manual_reactivation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = SimBroker(Config())
    state.write_text(json.dumps({  # état écrit par le lot v4, sans suivi global
        "day": broker.now.date().isoformat(), "day_start_equity": 1000, "raw_day_start": 1000, "trades_today": 0,
        "halted": False, "flatten_pending": False, "stop_reason": "", "opened_at": {}}), encoding="utf-8")
    eng, decider, journal = engine(broker, state, buy(**WIDE))
    assert eng.global_halt
    asyncio.run(eng.cycle())
    decider.decide.assert_not_called()
    assert not broker.pos and "global_halt" in kinds(journal)
    assert "réactivée" in engine_mod.reactivate_global_halt(state)
    restarted, decider, _ = engine(broker, state, buy(**WIDE))
    asyncio.run(restarted.cycle())
    decider.decide.assert_called()


def test_malformed_global_state_refuses_to_start(tmp_path):
    state = tmp_path / "risk_state.json"
    state.write_text(json.dumps({"day": None, "day_start_equity": 0, "raw_day_start": 0, "trades_today": 0,
                                 "halted": True, "flatten_pending": False, "stop_reason": "", "opened_at": {},
                                 "global": {"halt": "non"}}), encoding="utf-8")
    try:
        Engine(Config(), SimBroker(Config()), Mock(), Journal(":memory:"), state_path=state)
    except RuntimeError as e:
        assert "illisible" in str(e)
    else:
        raise AssertionError("état global mal formé accepté")


def test_size_capped_by_remaining_global_room():
    p, why = plan(acct=AccountState(1000, 1000, 0, 0, global_room_eur=1.0))
    assert p is None and why.startswith("frais aller-retour (3.80 EUR) ≥ budget de risque (1.00 EUR)")
    p, why = plan(RiskCfg(round_trip_fee_eur=0), acct=AccountState(1000, 1000, 0, 0, global_room_eur=1.0))
    assert why == "ok" and p.risk_eur <= 1.0 + 1e-9


def test_engine_passes_global_room_to_sizing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    broker.cfg.risk.round_trip_fee_eur = 0
    eng, decider, _ = engine(broker, tmp_path / "risk_state.json", buy(20, 30))
    asyncio.run(eng.cycle())
    broker.pos.clear()
    next_day(broker, 991)
    eng.high_water = 1100                  # seuil à 990 EUR : il reste 1 EUR
    asyncio.run(eng.cycle())
    assert not eng.global_halt and decider.decide.called
    assert broker.pos, "ouverture attendue, plafonnée"
    p = broker.pos["EURUSD"]
    loss_at_stop = abs(p["units"]) * abs(p["entry"] - p["sl"]) / 1.08
    assert loss_at_stop <= 1.0 + 0.01, loss_at_stop


# ============================================================================= backtest : stop franchi par un gap
def test_replay_gap_through_stop_fills_at_open():
    from bot.features import Bar
    from bot.replay import ReplayBroker

    bars = [Bar("2026-12-01T09:00:00+00:00", 1.08, 1.0801, 1.0799, 1.08),
            Bar("2026-12-01T09:01:00+00:00", 1.0750, 1.0752, 1.0748, 1.0750)]  # ouvre 30 pips sous le stop
    broker = ReplayBroker(Config(), bars, fee_eur=0, warmup=0)
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.0780, "tp": 1.09, "opened": broker.now}
    broker._tick()  # 1re bougie : stop non touché
    broker._tick()  # 2e bougie : gap
    [t] = broker.trades
    fill = 1.0750 - 0.3 * 0.0001          # ouverture côté bid : demi-spread de 0,6 pip
    assert t["why"] == "stop" and t["pnl"] == round(1000 * (fill - 1.08) / 1.0750, 2)  # pas -20 pips : -50,3


def test_replay_gap_adds_configured_stop_slippage_short_side():
    from bot.features import Bar
    from bot.replay import ReplayBroker

    cfg = Config()
    cfg.risk.stop_slippage_pips = 1
    bars = [Bar("2026-12-01T09:00:00+00:00", 1.08, 1.0801, 1.0799, 1.08),
            Bar("2026-12-01T09:01:00+00:00", 1.0850, 1.0852, 1.0848, 1.0850)]  # gap au-dessus du stop vendeur
    broker = ReplayBroker(cfg, bars, fee_eur=0, warmup=0)
    broker.pos["EURUSD"] = {"units": -1000, "entry": 1.08, "sl": 1.0820, "tp": 1.07, "opened": broker.now}
    broker._tick()
    broker._tick()
    fill = 1.0850 + 0.3 * 0.0001 + 1 * 0.0001  # achat côté ask + glissement du stop
    assert broker.trades[0]["pnl"] == round(-1000 * (fill - 1.08) / 1.0850, 2)


# ============================================================================= reprises de la revue (B)
class LateExecution(SimBroker):
    """Exécution réalisée ENTRE la lecture du capital et la lecture des exécutions (relevé incertain)."""
    hook = None

    async def equity_eur(self):
        eq = await super().equity_eur()
        if self.hook:
            self.hook(), setattr(self, "hook", None)
        return eq


def _stable_start(broker, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    eng, decider, journal = engine(broker, tmp_path / "risk_state.json")
    for _ in range(2):
        asyncio.run(eng.cycle())
        broker.step(15)
    return eng, journal


def test_execution_between_equity_and_snapshot_is_not_a_withdrawal(tmp_path, monkeypatch):
    broker = LateExecution(Config())
    eng, journal = _stable_start(broker, tmp_path, monkeypatch)
    broker.hook = lambda: realized(broker, 890)  # perte de 110 EUR réalisée pendant le relevé
    asyncio.run(eng.cycle())
    broker.step(15)
    asyncio.run(eng.cycle())
    assert "account_flow" not in kinds(journal), "perte réalisée prise pour un retrait"
    assert eng.global_halt and eng.capital_last == 890


class StaleEquity(SimBroker):
    """Le capital du courtier n'intègre pas encore une exécution déjà visible (décalage de mise à jour)."""
    stale = None

    async def equity_eur(self):
        if self.stale is not None:
            value, self.stale = self.stale, None
            return value
        return await super().equity_eur()


def test_execution_seen_before_equity_update_is_not_a_withdrawal(tmp_path, monkeypatch):
    broker = StaleEquity(Config())
    eng, journal = _stable_start(broker, tmp_path, monkeypatch)
    realized(broker, 890)
    broker.stale = 1000.0                        # exécution visible, capital pas encore mis à jour
    asyncio.run(eng.cycle())
    broker.step(15)
    asyncio.run(eng.cycle())
    assert "account_flow" not in kinds(journal) and eng.global_halt


def test_daily_and_global_crossed_together_both_locks_survive_reactivation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = SimBroker(Config())
    eng, _, _ = engine(broker, state)
    asyncio.run(eng.cycle())
    realized(broker, 890)                        # -11 % : seuils du jour ET global franchis ensemble
    broker.step(15)
    asyncio.run(eng.cycle())
    assert eng.global_halt and eng.halted
    engine_mod.reactivate_global_halt(state)
    realized(broker, 1000)                       # rebond le même jour
    broker.step(15)
    restarted, decider, _ = engine(broker, state, buy(**WIDE))
    asyncio.run(restarted.cycle())
    decider.decide.assert_not_called()
    assert not broker.pos


def test_non_finite_values_in_state_refuse_to_start(tmp_path):
    for field in ("high_water", "capital", "raw_origin", "flow_adjust"):
        state = tmp_path / f"{field}.json"
        g = {"raw_origin": 1000, "capital": 1000, "high_water": 1000, "halt": False, "reason": "", "flow_adjust": 0}
        g[field] = float("nan")
        state.write_text(json.dumps({"day": None, "day_start_equity": 0, "raw_day_start": 0, "trades_today": 0,
                                     "halted": True, "flatten_pending": False, "stop_reason": "",
                                     "opened_at": {}, "global": g}), encoding="utf-8")
        try:
            Engine(Config(), SimBroker(Config()), Mock(), Journal(":memory:"), state_path=state)
        except RuntimeError as e:
            assert "illisible" in str(e)
        else:
            raise AssertionError(f"{field} NaN accepté")


def test_loss_realized_during_decision_blocks_order_at_send(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    eng, decider, journal = engine(broker, tmp_path / "risk_state.json", buy(**WIDE))

    def decide_while_losing(market, pos):
        realized(broker, 890)                    # perte réalisée pendant l'appel au décideur
        return buy(**WIDE), None

    decider.decide.side_effect = decide_while_losing
    asyncio.run(eng.cycle())
    assert not broker.pos, "ordre envoyé sur le relevé initial"
    [(verdict,)] = journal.db.execute("SELECT verdict FROM decisions").fetchall()
    assert verdict.startswith("bloqué au point d'envoi"), verdict


def test_paper_global_halt_flattens_through_ibkr_and_persists(tmp_path):
    from test_audit_risk import MONDAY, bracket, ibkr, make_engine, market_orders, position

    b = ibkr()
    con = b.cons["EURUSD"]
    b.ib.ack = True
    bracket(b, con, entry_status="Filled", entry_filled=1000)
    b.ib.pos.append(position(con, 1000))
    state = tmp_path / "risk_state.json"
    eng, decider, journal = make_engine(b, buy(**WIDE), clock=lambda: MONDAY, tmp_path=tmp_path, state=state)
    eng.raw_origin, eng.high_water = 1000.0, 1200.0  # le compte papier vaut 1000 : -16,7 % depuis le plus haut
    asyncio.run(eng.cycle())
    assert eng.global_halt and "global_halt" in kinds(journal)
    assert len(market_orders(b)) == 1 and float(market_orders(b)[0].totalQuantity) == 1000
    assert json.loads(state.read_text(encoding="utf-8"))["global"]["halt"] is True
    decider.decide.assert_not_called()


# ============================================================================= flux déclarés, point d'envoi (v7)
def _stable(tmp_path, monkeypatch, broker, decision=None):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    eng, decider, journal = engine(broker, state, decision)
    asyncio.run(eng.cycle())
    broker.step(1)
    return eng, decider, journal, state


class LateSummary(SimBroker):
    """Résumé de compte en cache : le capital publié ignore la perte pendant quelques relevés."""
    stale = 0

    async def equity_eur(self):
        if self.stale:
            self.stale -= 1
            return 1000.0
        return await super().equity_eur()


def test_loss_published_late_is_never_taken_for_a_withdrawal(tmp_path, monkeypatch):
    broker = LateSummary(Config())
    eng, _, journal, _ = _stable(tmp_path, monkeypatch, broker)
    realized(broker, 890)
    broker.stale = 3                            # publiée 90 s plus tard, cycles de 30 s
    for _ in range(5):
        asyncio.run(eng.cycle())
        broker.step(1)
    assert "account_flow" not in kinds(journal)
    assert eng.capital_last == 890 and eng.global_halt


def test_undeclared_drop_while_flat_counts_as_loss(tmp_path, monkeypatch):
    broker = SimBroker(Config())
    eng, _, journal, _ = _stable(tmp_path, monkeypatch, broker)
    for _ in range(3):
        asyncio.run(eng.cycle())
        broker.step(1)
    broker.cash = 890                           # aucune exécution visible
    asyncio.run(eng.cycle())
    assert eng.global_halt and "account_flow" not in kinds(journal)


def test_declared_withdrawal_and_deposit_are_excluded(tmp_path, monkeypatch):
    for amount in (-200, 200):
        d = tmp_path / str(amount)
        d.mkdir()
        broker = SimBroker(Config())
        eng, _, journal, state = _stable(d, monkeypatch, broker)
        broker.cash += amount                   # bot arrêté
        broker.step(24 * 60)
        message = engine_mod.declare_flow(state, amount, journal, today=broker.now.date())
        assert "déclaré" in message and "account_flow" in kinds(journal)
        restarted, decider, _ = engine(broker, state)
        asyncio.run(restarted.cycle())
        assert not restarted.global_halt and not restarted.halted
        assert restarted.capital_last == 1000 and restarted.high_water == 1000
        decider.decide.assert_called()


def test_declaration_same_day_locks_until_tomorrow_and_lifts_nothing(tmp_path, monkeypatch):
    broker = SimBroker(Config())
    _, _, journal, state = _stable(tmp_path, monkeypatch, broker)
    broker.cash -= 200
    engine_mod.declare_flow(state, -200, journal, today=broker.now.date())
    restarted, decider, _ = engine(broker, state, buy(**WIDE))
    asyncio.run(restarted.cycle())
    assert restarted.halted and not restarted.global_halt and not broker.pos
    decider.decide.assert_not_called()


def test_declaration_refuses_invalid_input(tmp_path, monkeypatch):
    broker = SimBroker(Config())
    *_, state = _stable(tmp_path, monkeypatch, broker)
    for path, amount in ((state, float("nan")), (state, 0.0), (tmp_path / "absent.json", 10.0)):
        try:
            engine_mod.declare_flow(path, amount)
        except SystemExit:
            continue
        raise AssertionError(f"{amount} accepté")


def test_threshold_crossed_at_send_point_is_locked_and_survives_rebound(tmp_path, monkeypatch):
    broker = SimBroker(Config())
    eng, decider, _, state = _stable(tmp_path, monkeypatch, broker)

    def decide_while_losing(market, pos):
        realized(broker, 890)
        return buy(**WIDE), None

    decider.decide.side_effect = decide_while_losing
    asyncio.run(eng.cycle())
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["global"]["halt"] is True and saved["halted"] is True
    realized(broker, 1000)                       # rebond
    broker.step(1)
    decider.decide.side_effect = None
    decider.decide.return_value = (buy(**WIDE), None)
    asyncio.run(eng.cycle())
    assert not broker.pos and eng.global_halt


def test_loss_during_decision_journaling_blocks_order(tmp_path, monkeypatch):
    broker = SimBroker(Config())
    eng, decider, journal, _ = _stable(tmp_path, monkeypatch, broker)
    decider.decide.return_value = (buy(**WIDE), None)
    original = journal.decision

    def lose_while_writing(*a, **k):
        realized(broker, 890)
        return original(*a, **k)

    monkeypatch.setattr(journal, "decision", lose_while_writing)
    asyncio.run(eng.cycle())
    assert not broker.pos, "ordre parti après une perte survenue pendant la journalisation"
    assert eng.global_halt and eng.halted


def test_paper_loss_during_order_registration_blocks_bracket(tmp_path):
    from test_audit_risk import MONDAY, ibkr, make_engine

    b = ibkr()
    eng, _, _ = make_engine(b, buy(**WIDE), clock=lambda: MONDAY, tmp_path=tmp_path,
                            state=tmp_path / "risk_state.json")

    def lose_while_registering(*a, **k):
        b.equity_eur.return_value = 890.0

    b._register_orders = lose_while_registering
    asyncio.run(eng.cycle())
    assert not b.ib.placed, "bracket transmis après la perte"
    assert eng.global_halt and eng.halted


def test_breached_daily_and_global_limits_liquidate_with_closed_journal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = SimBroker(Config())
    eng, decider, journal = engine(broker, state)
    assert asyncio.run(eng.cycle())
    decider.reset_mock()

    broker.cash = 890
    broker.prices["EURUSD"] = 1.08
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.1, "opened": broker.now}
    original_close_all = broker.close_all
    seen = []

    async def close_all(*, reason):
        seen.append(json.loads(state.read_text(encoding="utf-8")))
        await original_close_all(reason=reason)

    broker.close_all = close_all
    journal.db.close()
    assert asyncio.run(eng.cycle())
    assert len(seen) == 1 and not broker.pos
    assert seen[0]["halted"] and seen[0]["global"]["halt"] and seen[0]["flatten_pending"]
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["halted"] and saved["global"]["halt"] and not saved["flatten_pending"]
    decider.decide.assert_not_called()
