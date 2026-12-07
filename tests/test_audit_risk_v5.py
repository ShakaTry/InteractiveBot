"""Audit du risque, lot 5 : points restants de la revue du lot 4 (F2 protection, F4 verrou, F5 STOP).

Faux IBKR local, aucune connexion, aucun ordre réel.
"""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ib_async import Order, OrderStatus, Trade  # noqa: E402

from bot.broker import SimBroker  # noqa: E402
from bot.closed_trades import new_bracket_id, order_reference  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.decision import hold  # noqa: E402

from test_audit_risk import BOT, MONDAY, buy, events, ibkr, make_engine, position  # noqa: E402


# ============================================================================= F2 quantité résiduelle inconnue
def _real_stop_after_open_order(b, con, qty=1000):
    """Stop tel que le crée ib_async.wrapper.openOrder : OrderStatus(orderId, status) sans filled ni remaining."""
    bid = new_bracket_id()
    o = Order(orderId=4242, clientId=BOT, action="SELL", totalQuantity=qty, orderType="STP", account="DU1",
              orderRef=order_reference(bid, "stop"), parentId=4241)
    t = Trade(contract=con, order=o, orderStatus=OrderStatus(orderId=4242, status="Submitted"))
    b.ib.trades.append(t)
    return t, bid


def test_f2_stop_without_remaining_yet_is_unknown_not_covered():
    b = ibkr()
    con = b.cons["EURUSD"]
    t, _ = _real_stop_after_open_order(b, con)
    assert t.orderStatus.remaining is None and t.orderStatus.filled is None
    assert asyncio.run(b.protected_units("EURUSD", 1000)) is None, "1000 unités couvertes fictivement"
    t.orderStatus.filled, t.orderStatus.remaining = 0, 1000  # orderStatus reçu
    assert asyncio.run(b.protected_units("EURUSD", 1000)) == 1000


def test_f2_open_order_window_does_not_let_engine_presume_protection(tmp_path):
    b = ibkr()
    con = b.cons["EURUSD"]
    b.ib.pos.append(position(con, 1000))
    _, bid = _real_stop_after_open_order(b, con)
    eng, decider, journal = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path)
    eng.opened_at["EURUSD"], eng.opened_bracket["EURUSD"] = MONDAY, bid  # identité et heure confirmées
    asyncio.run(eng.cycle())
    decider.decide.assert_not_called()  # état inconnu : ni décision ni présomption de stop
    assert "position_secured" not in events(journal)


# ============================================================================= F4 verrou avant le premier appel réseau
class Interrupted(SimBroker):
    """Coupure brutale (processus tué) pendant la première tentative de mise à plat."""

    def __init__(self, cfg, state):
        super().__init__(cfg)
        self.state, self.on_disk = state, None

    async def close_all(self, *, reason="fermeture forcée"):
        self.on_disk = json.loads(self.state.read_text(encoding="utf-8")) if self.state.exists() else None
        raise KeyboardInterrupt  # BaseException : ni except ni reprise


def test_f4_pending_flatten_persisted_before_first_network_call(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = Interrupted(Config(), state)
    eng, _, _ = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    (tmp_path / "STOP.txt").write_text("stop")
    try:
        asyncio.run(eng.cycle())
    except KeyboardInterrupt:
        pass
    assert broker.on_disk is not None, "aucun verrou sur disque pendant la mise à plat"
    assert broker.on_disk["flatten_pending"] is True and broker.on_disk["halted"] is True
    (tmp_path / "STOP.txt").unlink()
    second, decider, _ = make_engine(SimBroker(Config()), buy(), clock=lambda: broker.now, tmp_path=tmp_path,
                                     state=state)
    assert second.halted and second.flatten_pending


def test_f4_lock_write_failure_does_not_prevent_flattening(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.1, "opened": broker.now}
    eng, _, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path,
                                  state=tmp_path / "risk_state.json")
    monkeypatch.setattr(eng, "_save_state", Mock(side_effect=OSError("disque plein")))
    (tmp_path / "STOP.txt").write_text("stop")
    asyncio.run(eng.cycle())
    assert not broker.pos and "state_save_error" in events(journal)


# ============================================================================= F5 STOP après le contrôle
def _stop_during(eng_attr_owner, name, tmp_path, monkeypatch):
    original = getattr(eng_attr_owner, name)

    def with_stop(*a, **k):
        (tmp_path / "STOP.txt").write_text("stop")
        return original(*a, **k)

    monkeypatch.setattr(eng_attr_owner, name, with_stop)


def test_f5_stop_created_during_state_fsync_blocks_bracket(tmp_path, monkeypatch):
    b = ibkr()
    eng, _, journal = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path,
                                  state=tmp_path / "risk_state.json")
    monkeypatch.setattr("os.fsync", lambda fd, _w=(tmp_path / "STOP.txt"): _w.write_text("stop"))
    asyncio.run(eng.cycle())
    assert not b.ib.placed, "bracket envoyé alors que STOP est apparu pendant l'écriture de l'état"


def test_f5_stop_created_during_decision_journaling_blocks_bracket(tmp_path, monkeypatch):
    b = ibkr()
    eng, _, journal = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path)
    _stop_during(journal, "decision", tmp_path, monkeypatch)
    asyncio.run(eng.cycle())
    assert not b.ib.placed, "bracket envoyé alors que STOP est apparu pendant la journalisation"


def test_f5_stop_created_during_order_registration_blocks_bracket(tmp_path, monkeypatch):
    b = ibkr()
    eng, _, _ = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path)
    _stop_during(b, "_register_orders", tmp_path, monkeypatch)
    asyncio.run(eng.cycle())
    assert not b.ib.placed, "bracket transmis après l'apparition de STOP pendant l'enregistrement des ordres"
