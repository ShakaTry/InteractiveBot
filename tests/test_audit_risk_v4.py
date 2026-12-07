"""Audit du risque, lot 4 : un test par point repris de la revue du lot 3 (F1, F2, F3, F4, F5, F7).

Mêmes outils que test_audit_risk.py : faux IBKR local, aucune connexion, aucun ordre réel.
"""
import asyncio
import json
import sys
from datetime import timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.broker import SimBroker  # noqa: E402
from bot.closed_trades import new_bracket_id, order_reference  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.decision import hold  # noqa: E402

from test_audit_risk import (  # noqa: E402
    MANUAL, MONDAY, _mock_ib_broker, bracket, buy, events, fill, ibkr, make_engine, market_orders, order, plan,
    position, trade,
)


# ============================================================================= F1 sortie au marché
def _filled_position():
    b = ibkr()
    con = b.cons["EURUSD"]
    b.ib.ack = True
    bracket(b, con, entry_status="Filled", entry_filled=1000)
    b.ib.pos.append(position(con, 1000))
    return b, con


def test_f1_market_exit_revealed_by_reread_is_not_doubled():
    b, con = _filled_position()
    hidden = trade(con, order("SELL", 1000, "MKT", ref=order_reference(new_bracket_id(), "kill switch")))

    async def reread_reveals_exit():  # absente du cache, renvoyée par reqAllOpenOrders
        if hidden not in b.ib.trades:
            b.ib.trades.append(hidden)
        return b.ib.openTrades()

    b.ib.reqAllOpenOrdersAsync = reread_reveals_exit
    assert asyncio.run(b.close("EURUSD")) is False
    assert not market_orders(b), "2e sortie au marché envoyée"


@pytest.mark.parametrize("code", [1100, 1101])
def test_f1_link_event_during_reread_blocks_market_exit(code):
    b, _ = _filled_position()

    async def reread_with_link_event():
        b._on_ib_error(-1, code, "liaison", None)
        return b.ib.pos

    b.ib.reqPositionsAsync = reread_with_link_event
    assert asyncio.run(b.close("EURUSD")) is False
    assert not market_orders(b), "fermeture envoyée sur un état devenu non fiable"


# ============================================================================= F2 heure d'entrée et identité
def _bracket_without_fill(b):
    """Position couverte par un bracket du bot dont l'exécution d'entrée n'est plus renvoyée par IBKR."""
    con = b.cons["EURUSD"]
    bid, trades = bracket(b, con, entry_status="Filled", entry_filled=1000)
    b.ib.pos.append(position(con, 1000))
    return bid, trades


def test_f2_saved_time_of_another_bracket_is_not_reused(tmp_path):
    b = ibkr()
    _bracket_without_fill(b)
    eng, decider, journal = make_engine(b, hold("t"), clock=lambda: MONDAY, tmp_path=tmp_path)
    eng.opened_at["EURUSD"], eng.opened_bracket["EURUSD"] = MONDAY - timedelta(minutes=10), new_bracket_id()
    asyncio.run(eng.cycle())
    assert "position_secured" in events(journal), "heure d'un autre bracket utilisée"
    decider.decide.assert_not_called()


def test_f2_saved_time_reused_when_bracket_identity_confirmed(tmp_path):
    b = ibkr()
    bid, _ = _bracket_without_fill(b)
    eng, decider, journal = make_engine(b, hold("t"), clock=lambda: MONDAY, tmp_path=tmp_path)
    eng.opened_at["EURUSD"], eng.opened_bracket["EURUSD"] = MONDAY - timedelta(minutes=10), bid
    asyncio.run(eng.cycle())
    assert "position_secured" not in events(journal)
    decider.decide.assert_called_once()


def test_f2_cache_cleared_when_bracket_changes_between_cycles(tmp_path):
    b = ibkr()
    con = b.cons["EURUSD"]
    _, (entry, _, _) = _bracket_without_fill(b)
    b.ib.fill_list.append(fill(con, entry.order.orderRef, order_id=entry.order.orderId, when=MONDAY))
    now = [MONDAY + timedelta(minutes=5)]
    eng, _, journal = make_engine(b, hold("t"), clock=lambda: now[0], tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    assert "position_secured" not in events(journal)
    for t in b.ib.trades:  # le bracket A est terminé ; un bracket B le remplace, sans exécution connue
        t.orderStatus.status = "Cancelled"
    bracket(b, con, entry_status="Filled", entry_filled=1000)
    now[0] += timedelta(minutes=5)
    asyncio.run(eng.cycle())
    assert "position_secured" in events(journal), "heure du bracket A réutilisée pour le bracket B"


def test_f2_bracket_identity_recorded_at_placement(tmp_path):
    b = ibkr()
    eng, _, _ = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    [entry] = [o for o in b.ib.placed if o.orderRef.endswith(":E")]
    assert eng.opened_bracket["EURUSD"] == entry.orderRef.split(":")[1]


# ============================================================================= F3 synchronisation
def test_f3_1101_during_resync_is_not_overwritten():
    b = ibkr()
    b._on_ib_error(-1, 1101, "data lost", None)

    async def reread_with_new_loss():
        b._on_ib_error(-1, 1101, "data lost again", None)
        return b.ib.pos

    b.ib.reqPositionsAsync = reread_with_new_loss
    asyncio.run(b.ensure_connected())
    assert not b.ready, "synchronisation déclarée réussie malgré une perte survenue pendant la relecture"


def test_f3_1101_during_connect_is_not_overwritten():
    b = _mock_ib_broker()
    b.ib.connectAsync.side_effect = lambda *a, **k: b.ib.errorEvent.emit(-1, 1101, "data lost", None)
    asyncio.run(b.connect())
    assert not b.ready


# ============================================================================= F4 persistance du verrou
class Stuck(SimBroker):
    async def is_flat(self):
        return False


def test_f4_unconfirmed_stop_before_first_day_is_persisted(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = Stuck(Config())
    first, _, _ = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    (tmp_path / "STOP.txt").write_text("stop")
    asyncio.run(first.cycle())
    assert first.flatten_pending and first.day is None
    assert state.exists(), "verrou non enregistré"
    assert json.loads(state.read_text(encoding="utf-8"))["flatten_pending"] is True
    (tmp_path / "STOP.txt").unlink()  # STOP retiré avant le redémarrage : le verrou doit tenir
    second, decider, journal = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    assert second.halted and second.flatten_pending
    asyncio.run(second.cycle())
    decider.decide.assert_not_called()
    assert not broker.pos


# ============================================================================= F5 kill switch
def test_f5_stop_created_during_preparation_blocks_bracket(tmp_path):
    b = ibkr()
    eng, decider, journal = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path)

    def decide_then_stop(market, pos):
        (tmp_path / "STOP.txt").write_text("stop")  # créé pendant l'appel IA
        return buy(), None

    decider.decide.side_effect = decide_then_stop
    asyncio.run(eng.cycle())
    assert not b.ib.placed, "bracket envoyé alors que STOP est présent"
    assert eng.trades_today == 0 and "EURUSD" not in eng.opened_at


class RealtimeSim(SimBroker):
    realtime = True

    def __init__(self, cfg):
        super().__init__(cfg)
        self.sleeps = []

    async def sleep(self, seconds):
        self.sleeps.append(seconds)


def test_f5_stop_not_yet_handled_shortens_wait(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = RealtimeSim(Config())
    eng, decider, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path)

    def decide_then_stop(market, pos):
        (tmp_path / "STOP.txt").write_text("stop")
        return hold("t"), None

    decider.decide.side_effect = decide_then_stop
    asyncio.run(eng.run(max_cycles=2))
    assert eng.halted and "emergency_stop" in events(journal)
    assert sum(broker.sleeps) <= 5, f"attente de {sum(broker.sleeps)} s avant de traiter STOP"


def test_f5_manual_order_still_active_is_not_flat(tmp_path):
    b = ibkr()
    b.ib.ack = True
    b.ib.trades.append(trade(b.cons["EURUSD"], order("BUY", 5000, "LMT", client=MANUAL)))  # même compte, TWS
    assert asyncio.run(b.is_flat()) is False
    eng, _, journal = make_engine(b, hold("t"), clock=lambda: MONDAY, tmp_path=tmp_path)
    (tmp_path / "STOP.txt").write_text("stop")
    assert asyncio.run(eng.cycle()) is True, "le bot s'est arrêté avec un ordre manuel encore actif"
    assert eng.flatten_pending and "emergency_stop_done" not in events(journal)


# ============================================================================= F7 débordements
@pytest.mark.parametrize("kw", [dict(tp=1e308), dict(tp=float.fromhex("0x1.fffffffffffffp+1023"))], ids=["1e308", "max_float"])
def test_f7_huge_finite_target_refused_without_overflow(kw):
    p, why = plan(buy(sl=20, **kw))
    assert p is None and why.startswith("calcul hors limites"), (p, why)
