"""Audit du risque (lot 3, sur la 003 v3) : chaque test reproduit un constat de la revue.

Aucune connexion à IBKR : FakeIB imite l'état local d'ib_async (ordres, positions, exécutions, accusés).
Aucune dépendance au config.yaml local.
"""
import asyncio
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from eventkit import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import engine as engine_mod  # noqa: E402
from bot.broker import IbkrBroker, SimBroker  # noqa: E402
from bot.closed_trades import new_bracket_id, order_reference  # noqa: E402
from bot.config import Config, RiskCfg, load_config  # noqa: E402
from bot.decision import Decision, hold  # noqa: E402
from bot.engine import Engine, market_open  # noqa: E402
from bot.features import Bar  # noqa: E402
from bot.journal import Journal  # noqa: E402
from bot.risk import AccountState, RiskManager  # noqa: E402

MONDAY = datetime(2026, 12, 7, 10, 0, tzinfo=timezone.utc)
SATURDAY = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)
BOT, MANUAL, OTHER_CLIENT, OTHER_ACCOUNT = 17, 0, 99, "DU999"
DONE = {"Filled", "Cancelled", "ApiCancelled", "Inactive"}
BARS = [Bar((MONDAY - timedelta(minutes=40 - i)).isoformat(), 1.08, 1.0801, 1.0799, 1.08) for i in range(40)]


def buy(sl=20, tp=200):  # objectif lointain : passe le filtre « objectif net de frais » (3,8 EUR de frais)
    return Decision(action="BUY", confidence=0.9, stop_loss_pips=sl, take_profit_pips=tp, reasoning="t")


def sell(sl=20, tp=30):
    return Decision(action="SELL", confidence=0.9, stop_loss_pips=sl, take_profit_pips=tp, reasoning="t")


def events(journal):
    return [k for (k,) in journal.db.execute("SELECT kind FROM events ORDER BY rowid")]


# ----------------------------------------------------------------------------- faux IBKR
_ids = iter(range(1000, 10**6))


def order(action, qty, kind, *, account="DU1", client=BOT, ref="", parent=0):
    return SimpleNamespace(action=action, totalQuantity=qty, orderType=kind, account=account, clientId=client,
                           orderRef=ref, orderId=next(_ids), parentId=parent)


def trade(con, o, status="Submitted", filled=0.0):
    return SimpleNamespace(contract=con, order=o, orderStatus=SimpleNamespace(
        status=status, filled=filled, remaining=float(o.totalQuantity) - filled))


class FakeIB:
    """ack=False : annulation jamais confirmée (PendingCancel). on_cancel : effets d'un accusé (exécution
    tardive...). fresh_positions : positions renvoyées par une relecture (reqPositions), pas par le cache."""

    def __init__(self):
        self.trades, self.pos, self.fill_list, self.cancelled, self.placed = [], [], [], [], []
        self.ack, self.on_cancel, self.fresh_positions = False, None, None
        self.connected, self.global_cancel = True, False
        self.client = SimpleNamespace(getReqId=lambda: next(_ids))
        self.resyncs = 0

    def openTrades(self):
        return [t for t in self.trades if t.orderStatus.status not in DONE]

    def positions(self, account=""):
        return [p for p in self.pos if not account or p.account == account]

    def fills(self):
        return self.fill_list

    def isConnected(self):
        return self.connected

    def reqGlobalCancel(self):
        self.global_cancel = True

    async def reqPositionsAsync(self):
        self.resyncs += 1
        if self.fresh_positions is not None:
            self.pos = self.fresh_positions
        return self.pos

    async def reqAllOpenOrdersAsync(self):
        return self.openTrades()

    def bracketOrder(self, action, qty, limit, tp, sl):
        rev = "SELL" if action == "BUY" else "BUY"
        parent = order(action, qty, "LMT")
        return [parent, order(rev, qty, "LMT", parent=parent.orderId), order(rev, qty, "STP", parent=parent.orderId)]

    def placeOrder(self, con, o):
        o.clientId = BOT
        t = SimpleNamespace(contract=con, order=o, orderStatus=SimpleNamespace(
            status="Submitted", filled=0.0, remaining=float(o.totalQuantity)))
        self.trades.append(t)
        self.placed.append(o)
        return t

    def cancelOrder(self, o):
        self.cancelled.append(o)
        for t in self.trades:
            if t.order is o:
                t.orderStatus.status = "Cancelled" if self.ack else "PendingCancel"
        if self.ack and self.on_cancel:
            self.on_cancel(o)


def contract(symbol, con_id):
    return SimpleNamespace(conId=con_id, secType="CASH", symbol=symbol[:3], currency=symbol[3:])


def position(con, qty, account="DU1"):
    return SimpleNamespace(account=account, contract=con, position=qty)


def ibkr(symbols=("EURUSD",), *, dry_run=False):
    cfg = Config(mode="paper", dry_run=dry_run, market={"symbols": list(symbols)})
    b = IbkrBroker.__new__(IbkrBroker)
    b.cfg, b.dry_run, b.account, b.journal = cfg, dry_run, "DU1", None
    b._recorded_fills, b._listening_for_fills, b._listening_for_errors, b._ticks = {}, False, False, {}
    b.synced, b.link_ok = True, True
    b.CANCEL_WAIT_S = 0
    b.ib = FakeIB()
    b.cons = {s: contract(s, i + 1) for i, s in enumerate(symbols)}
    b._contract = AsyncMock(side_effect=lambda s: b.cons[s])
    b.equity_eur = AsyncMock(return_value=1000.0)
    b.quote = AsyncMock(return_value=(1.08, 1.08008))
    b.bars = AsyncMock(return_value=BARS)
    b.min_tick = AsyncMock(return_value=0.00005)
    b.to_eur = AsyncMock(side_effect=lambda c: 1.0 if c in ("EUR", "GBP") else 1 / 1.08004)
    b.sleep = AsyncMock()
    return b


def bracket(b, con, qty=1000, *, entry_status="Submitted", entry_filled=0.0, stop_status="Submitted",
            stop_filled=0.0, stop_qty=None):
    """Bracket du bot au format IB3 (même identifiant, enfants rattachés à l'entrée)."""
    bid = new_bracket_id()
    e = order("BUY", qty, "LMT", ref=order_reference(bid, "entrée"))
    t = order("SELL", qty, "LMT", ref=order_reference(bid, "objectif"), parent=e.orderId)
    s = order("SELL", stop_qty or qty, "STP", ref=order_reference(bid, "stop"), parent=e.orderId)
    trades = [trade(con, e, entry_status, entry_filled), trade(con, t), trade(con, s, stop_status, stop_filled)]
    b.ib.trades += trades
    return bid, trades


def fill(con, ref, *, order_id, client=BOT, side="BOT", when=MONDAY, account="DU1"):
    return SimpleNamespace(contract=con, execution=SimpleNamespace(
        acctNumber=account, clientId=client, orderId=order_id, orderRef=ref, side=side, time=when))


def make_engine(broker, decision, *, clock, tmp_path, state=None):
    decider = Mock()
    decider.decide.return_value = (decision, None)
    journal = Journal(":memory:")
    broker.cfg.risk.kill_switch_file = str(tmp_path / "STOP.txt")
    eng = Engine(broker.cfg, broker, decider, journal, clock=clock, publish_status=False,
                 **({"state_path": state} if state else {}))
    return eng, decider, journal


def market_orders(b):
    return [o for o in b.ib.placed if getattr(o, "orderType", "") == "MKT"]


# ============================================================================= F1 entrées et fermetures
def test_f1_unfilled_entry_is_cancelled_not_doubled(tmp_path):
    b = ibkr()
    now = [MONDAY]
    eng, _, _ = make_engine(b, buy(), clock=lambda: now[0], tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    now[0] += timedelta(minutes=15)
    asyncio.run(eng.cycle())  # entrée toujours pas exécutée, aucune position
    entries = [o for o in b.ib.placed if o.orderRef.endswith(":E")]
    assert len(entries) == 1, "un 2e bracket a été envoyé"
    assert b.ib.cancelled == [entries[0]], "seule l'entrée doit être annulée"


def test_f1_close_cancels_only_this_bots_orders():
    b = ibkr()
    con = b.cons["EURUSD"]
    b.ib.ack = True
    _, (entry, target, stop) = bracket(b, con, entry_status="Filled", entry_filled=1000)
    unrelated_same_client = order("SELL", 500, "LMT", ref="ordre-perso")                 # même compte, même client
    other_client = order("SELL", 5000, "STP", client=OTHER_CLIENT, ref=stop.order.orderRef)
    other_account = order("SELL", 5000, "STP", account=OTHER_ACCOUNT, client=MANUAL)
    b.ib.trades += [trade(con, unrelated_same_client), trade(con, other_client), trade(con, other_account)]
    b.ib.pos.append(position(con, 1000))
    assert asyncio.run(b.close("EURUSD")) is not False
    assert set(map(id, b.ib.cancelled)) == {id(target.order), id(stop.order)}
    assert len(market_orders(b)) == 1


def test_f1_market_exit_waits_for_cancel_acknowledgement():
    b = ibkr()
    con = b.cons["EURUSD"]
    _, (_, target, stop) = bracket(b, con, entry_status="Filled", entry_filled=1000)
    b.ib.pos.append(position(con, 1000))
    assert asyncio.run(b.close("EURUSD")) is False
    assert stop.orderStatus.status == "PendingCancel"
    assert not market_orders(b), "vente au marché envoyée alors que le stop peut encore s'exécuter"
    target.orderStatus.status = stop.orderStatus.status = "Cancelled"  # accusés reçus
    assert asyncio.run(b.close("EURUSD")) is True
    assert len(market_orders(b)) == 1


def test_f1_market_exit_uses_position_reread_after_late_fill():
    b = ibkr()
    con = b.cons["EURUSD"]
    b.ib.ack = True
    bracket(b, con, entry_status="Filled", entry_filled=1000)
    b.ib.pos.append(position(con, 1000))
    b.ib.fresh_positions = [position(con, 600)]  # l'objectif a exécuté 400 unités pendant l'annulation
    asyncio.run(b.close("EURUSD"))
    [mkt] = market_orders(b)
    assert float(mkt.totalQuantity) == 600


def test_f1_account_flatten_never_uses_global_cancel_or_touches_others():
    b = ibkr()
    con = b.cons["EURUSD"]
    b.ib.ack = True
    mine = order("SELL", 500, "LMT", ref="ordre-perso")
    other_account = order("SELL", 5000, "STP", account=OTHER_ACCOUNT, client=MANUAL)
    b.ib.trades += [trade(con, mine), trade(con, other_account)]
    asyncio.run(b.close_all())
    assert not b.ib.global_cancel
    assert mine in b.ib.cancelled and other_account not in b.ib.cancelled


def test_f1_dry_run_with_foreign_orders_still_decides_without_phantom_cancels(tmp_path):
    b = ibkr(dry_run=True)
    con = b.cons["EURUSD"]
    b.ib.trades.append(trade(con, order("BUY", 5000, "LMT", account=OTHER_ACCOUNT, client=MANUAL)))
    now = [MONDAY]
    eng, decider, journal = make_engine(b, hold("t"), clock=lambda: now[0], tmp_path=tmp_path)
    for _ in range(2):
        asyncio.run(eng.cycle())
        now[0] += timedelta(minutes=15)
    assert decider.decide.call_count == 2
    assert "stale_entry_cancel" not in events(journal) and not b.ib.cancelled


def test_f1_market_closed_cancels_pending_entry_without_position(tmp_path):
    b = ibkr()
    b.ib.ack = True
    _, (entry, _, _) = bracket(b, b.cons["EURUSD"])
    eng, _, _ = make_engine(b, hold("t"), clock=lambda: SATURDAY, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    assert entry.order in b.ib.cancelled


def test_f1_unacknowledged_cancel_keeps_capacity_reserved(tmp_path):
    b = ibkr(("EURUSD", "GBPUSD"))
    bracket(b, b.cons["EURUSD"], entry_status="PendingCancel")
    eng, _, _ = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path)
    assert eng.cfg.risk.max_open_positions == 1
    asyncio.run(eng.cycle())
    assert not b.ib.placed, "une 2e entrée a été envoyée alors que la 1re n'est pas encore annulée"


def _partial_after_ack(stop_qty, stop_status):
    """Entrée annulée (accusé reçu) après 400 unités exécutées ; le stop dépend du comportement IBKR."""
    b = ibkr()
    con = b.cons["EURUSD"]
    b.ib.ack = True
    bid, (entry, target, stop) = bracket(b, con, entry_status="Cancelled", entry_filled=400,
                                         stop_qty=stop_qty, stop_status=stop_status)
    b.ib.pos.append(position(con, 400))
    b.ib.fill_list.append(fill(con, entry.order.orderRef, order_id=entry.order.orderId, when=MONDAY - timedelta(minutes=5)))
    return b, stop


def test_f1_partial_fill_cancel_acknowledged_stop_adjusted_is_kept(tmp_path):
    b, stop = _partial_after_ack(400, "Submitted")
    eng, _, journal = make_engine(b, hold("t"), clock=lambda: MONDAY, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    assert stop.order not in b.ib.cancelled and not market_orders(b)
    assert "position_secured" not in events(journal)


@pytest.mark.parametrize("stop_qty,stop_status", [(1000, "Submitted"), (400, "Cancelled")],
                         ids=["stop_non_ajuste_1000", "stop_annule_avec_parent"])
def test_f1_partial_fill_cancel_acknowledged_unsafe_stop_is_secured(tmp_path, stop_qty, stop_status):
    b, _ = _partial_after_ack(stop_qty, stop_status)
    eng, _, journal = make_engine(b, hold("t"), clock=lambda: MONDAY, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    assert "position_secured" in events(journal)
    [mkt] = market_orders(b)
    assert float(mkt.totalQuantity) == 400


# ============================================================================= F2 protection et datation
def test_f2_protection_counts_only_working_unfilled_stop_quantity():
    b = ibkr()
    con = b.cons["EURUSD"]
    bracket(b, con, entry_status="Filled", entry_filled=1000, stop_status="PendingCancel", stop_filled=900)
    assert asyncio.run(b.protected_units("EURUSD", 1000)) == 0
    b.ib.trades.clear()
    bracket(b, con, entry_status="Filled", entry_filled=1000, stop_filled=900)
    assert asyncio.run(b.protected_units("EURUSD", 1000)) == 100
    b.link_ok = False
    assert asyncio.run(b.protected_units("EURUSD", 1000)) is None, "état non fiable : rien à présumer"


def test_f2_entry_time_is_first_verified_fill_of_current_bracket():
    b = ibkr()
    con = b.cons["EURUSD"]
    bid, (entry, _, _) = bracket(b, con, entry_status="Filled", entry_filled=1000)
    ref, oid = entry.order.orderRef, entry.order.orderId
    t_first, t_second = MONDAY - timedelta(minutes=30), MONDAY - timedelta(minutes=20)
    b.ib.fill_list += [
        fill(con, ref, order_id=oid, client=OTHER_CLIENT, when=MONDAY - timedelta(hours=5)),  # autre client
        fill(con, ref, order_id=oid + 1, when=MONDAY - timedelta(hours=4)),                    # autre ordre
        fill(con, order_reference(new_bracket_id(), "entrée"), order_id=7, when=MONDAY - timedelta(hours=3)),
        fill(con, ref, order_id=oid, when=t_second),
        fill(con, ref, order_id=oid, when=t_first),
    ]
    assert asyncio.run(b.entry_time("EURUSD", 1000)) == (t_first, bid)


def test_f2_restart_position_without_stop_is_secured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": None, "tp": 2.0, "opened": broker.now}
    eng, decider, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    assert not broker.pos and "position_secured" in events(journal)
    decider.decide.assert_not_called()


def test_f2_position_with_unknown_entry_time_is_secured(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.10}
    eng, _, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    assert not broker.pos and "position_secured" in events(journal)


def test_f2_adopted_position_keeps_its_real_age(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())  # durée max 60 min
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 0.5, "tp": 2.0,
                            "opened": broker.now - timedelta(minutes=50)}
    eng, _, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    assert broker.pos and "position_adopted" in events(journal)
    broker.step(15)
    asyncio.run(eng.cycle())
    assert not broker.pos, "65 min après l'entrée réelle, la position aurait dû être fermée"


def test_f2_restart_does_not_reset_position_age(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = SimBroker(Config())
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 0.5, "tp": 2.0, "bracket": "B1",
                            "opened": broker.now - timedelta(minutes=50)}
    first, _, _ = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    asyncio.run(first.cycle())
    del broker.pos["EURUSD"]["opened"]  # l'exécution d'origine n'est plus renvoyée ; le bracket B1 reste identifié
    broker.step(15)
    second, _, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    asyncio.run(second.cycle())
    assert not broker.pos and "max_holding_close" in events(journal)  # âge réel repris, pas une mise en sécurité


def test_f2_unknown_protection_presumes_nothing(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)

    class Unreliable(SimBroker):
        async def protected_units(self, symbol, units):
            return None

    broker = Unreliable(Config())
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.1, "opened": broker.now}
    eng, decider, _ = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path)
    asyncio.run(eng.cycle())
    decider.decide.assert_not_called()
    assert broker.pos


# ============================================================================= F3 connexion et synchronisation
def test_f3_real_connectasync_sync_timeouts_raise_and_block(monkeypatch):
    broker = IbkrBroker(Config(mode="paper"), dry_run=False)
    broker.CONNECT_TIMEOUT = 0.05
    ib = broker.ib

    async def never(*_a, **_k):
        await asyncio.sleep(3600)

    ib.client.connectAsync = AsyncMock()
    ib.client.getAccounts = lambda: ["DU123"]
    ib.client.isReady = lambda: True
    ib.wrapper.accounts = ["DU123"]
    monkeypatch.setattr(ib, "_startupRequests", lambda *a, **k: {"positions": never, "open orders": never})
    monkeypatch.setattr(ib, "reqExecutionsAsync", never)
    with pytest.raises(ConnectionError):
        asyncio.run(broker.connect())
    assert not broker.ready


def _mock_ib_broker():
    b = IbkrBroker.__new__(IbkrBroker)
    b.cfg, b.journal, b._recorded_fills, b._listening_for_fills = Config(mode="paper"), None, {}, False
    b.ib = Mock()
    b.ib.connectAsync = AsyncMock()
    b.ib.managedAccounts.return_value = ["DU1"]
    b.ib.isConnected.return_value = True
    b.ib.errorEvent, b.ib.execDetailsEvent, b.ib.commissionReportEvent = Event(), Event(), Event()
    return b


def test_f3_1100_emitted_during_connect_is_not_lost():
    b = _mock_ib_broker()
    b.ib.connectAsync = AsyncMock(side_effect=lambda *a, **k: b.ib.errorEvent.emit(-1, 1100, "lost", None))
    asyncio.run(b.connect())
    assert not b.ready


def test_f3_1100_between_cycle_check_and_send_blocks_bracket(tmp_path):
    b = ibkr()
    eng, decider, journal = make_engine(b, buy(), clock=lambda: MONDAY, tmp_path=tmp_path)

    def decide_while_link_drops(market, position):
        b._on_ib_error(-1, 1100, "lost", None)  # arrive pendant l'appel IA
        return buy(), None

    decider.decide.side_effect = decide_while_link_drops
    asyncio.run(eng.cycle())
    assert not b.ib.placed
    assert asyncio.run(b.place_bracket("EURUSD", SimpleNamespace())) is False


def test_f3_link_codes_block_openings_and_1101_resyncs():
    b = ibkr()
    assert b.ready
    b._on_ib_error(-1, 1100, "lost", None)
    assert not b.ready
    b._on_ib_error(-1, 1102, "restored", None)
    assert b.ready
    b._on_ib_error(-1, 2110, "TWS-server broken", None)
    assert not b.ready
    b._on_ib_error(-1, 1101, "restored, data lost", None)
    assert not b.ready
    asyncio.run(b.ensure_connected())
    assert b.ib.resyncs == 1 and b.ready
    b.ib.connected = False
    b.connect = AsyncMock()
    asyncio.run(b.ensure_connected())
    b.connect.assert_awaited_once()


def test_f3_reconnect_subscribes_each_handler_once():
    b = _mock_ib_broker()
    b._on_ib_error = Mock(wraps=b._on_ib_error)

    async def go():
        await b.connect()
        await b.connect()
        b.ib.errorEvent.emit(-1, 1100, "x", None)
        assert b._on_ib_error.call_count == 1
        assert b.ib.connectAsync.await_args.kwargs.get("raiseSyncErrors") is True
        await b.disconnect()
        b.ib.errorEvent.emit(-1, 1100, "x", None)
        assert b._on_ib_error.call_count == 1

    asyncio.run(go())


def test_f3_no_decision_while_not_synced(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    broker.ready = False
    eng, decider, journal = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path)
    asyncio.run(eng.run(max_cycles=2))
    decider.decide.assert_not_called()
    assert events(journal).count("sync_pending") == 1


# ============================================================================= F4 perte journalière et état
def test_f4_new_trade_cannot_push_day_loss_past_limit():
    acct = AccountState(equity_eur=982, day_start_equity_eur=1000, trades_today=0, open_positions=0)
    plan, why = RiskManager(RiskCfg()).plan(buy(sl=20, tp=30), acct, bid=1.08, ask=1.08008, pip=0.0001,
                                            tick=0.00005, quote_to_eur=1 / 1.08004, base_to_eur=1.0)
    assert plan is None or plan.risk_eur <= 2.0 + 1e-9, (plan, why)


def test_f4_daily_halt_and_counters_survive_restart(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = SimBroker(Config())
    first, _, _ = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    asyncio.run(first.cycle())
    assert first.trades_today == 1
    broker.pos.clear()
    broker.cash = 975.0  # -2,5 % sur la journée
    asyncio.run(first.cycle())
    assert first.halted
    second, decider, _ = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    asyncio.run(second.cycle())
    assert second.halted and second.day_start_equity == 1000 and second.trades_today == 1
    decider.decide.assert_not_called()
    assert not broker.pos


def test_f4_unconfirmed_liquidation_lock_survives_utc_day_change(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"

    class Stuck(SimBroker):
        async def is_flat(self):
            return False  # mise à plat jamais constatée

    broker = Stuck(Config())
    first, _, _ = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    asyncio.run(first.cycle())
    broker.cash = 975.0
    broker.pos.clear()
    asyncio.run(first.cycle())
    assert first.flatten_pending
    broker.step(24 * 60)  # lendemain UTC
    second, decider, _ = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path, state=state)
    asyncio.run(second.cycle())
    assert second.halted and not broker.pos
    decider.decide.assert_not_called()


def test_f4_state_write_failures_block_openings_but_not_risk_reduction(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = SimBroker(Config())
    eng, decider, journal = make_engine(broker, buy(), clock=lambda: broker.now, tmp_path=tmp_path,
                                        state=tmp_path / "risk_state.json")
    monkeypatch.setattr(eng, "_save_state", Mock(side_effect=OSError("disque plein")))
    for _ in range(2):
        asyncio.run(eng.cycle())
        broker.step(15)
    assert not broker.trades and not broker.pos, "un bracket est parti sans état enregistré"
    assert events(journal).count("state_save_error") == 1
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": None, "tp": 2.0, "opened": broker.now}
    asyncio.run(eng.cycle())
    assert not broker.pos, "la mise en sécurité doit rester possible"


def test_f4_unreadable_state_refuses_to_start(tmp_path):
    state = tmp_path / "risk_state.json"
    state.write_text("{pas du json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="illisible"):
        Engine(Config(), SimBroker(Config()), Mock(), Journal(":memory:"), state_path=state)


# ============================================================================= F5 kill switch
class DeadBroker(SimBroker):
    """TWS injoignable dès le démarrage : connexions refusées, fermetures impossibles."""
    realtime = True

    def __init__(self, cfg):
        super().__init__(cfg)
        self.sleeps = []

    async def connect(self):
        raise ConnectionError("connexion refusée")

    async def ensure_connected(self):
        raise ConnectionError("connexion refusée")

    async def close_all(self, *, reason="fermeture forcée"):
        raise ConnectionError("connexion refusée")

    async def sleep(self, seconds):
        self.sleeps.append(seconds)


def test_f5_stop_at_startup_with_refused_connection_retries_spaced(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = DeadBroker(Config())
    eng, _, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path)
    (tmp_path / "STOP.txt").write_text("stop")
    asyncio.run(eng.run(max_cycles=3))
    assert sum(broker.sleeps) >= 5 + 10 + 20 and max(broker.sleeps) <= 5, broker.sleeps
    ev = events(journal)
    assert ev.count("emergency_stop") == 1 and ev.count("emergency_stop_pending") == 1
    assert "emergency_stop_done" not in ev and eng.halted and eng.flatten_pending


def test_f5_stale_cache_with_link_down_is_not_a_success(tmp_path):
    b = ibkr()
    b._on_ib_error(-1, 1100, "lost", None)  # socket locale active, liaison IBKR coupée, caches vides
    eng, _, journal = make_engine(b, hold("t"), clock=lambda: MONDAY, tmp_path=tmp_path)
    (tmp_path / "STOP.txt").write_text("stop")
    assert asyncio.run(eng.cycle()) is True, "le bot s'est arrêté sur un état périmé"
    assert eng.flatten_pending and "emergency_stop_done" not in events(journal)
    b._on_ib_error(-1, 1102, "restored", None)
    assert asyncio.run(eng.cycle()) is False
    assert b.ib.resyncs >= 1 and "emergency_stop_done" in events(journal)


class FlatLaterBroker(SimBroker):
    def __init__(self, cfg):
        super().__init__(cfg)
        self.closes = 0

    async def close_all(self, *, reason="fermeture forcée"):
        self.closes += 1
        if self.closes >= 2:
            self.pos.clear()


def test_f5_stop_success_announced_only_once_flat(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = FlatLaterBroker(Config())
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.1, "opened": broker.now}
    eng, _, journal = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path)
    (tmp_path / "STOP.txt").write_text("stop")
    asyncio.run(eng.run(max_cycles=5))
    assert broker.closes == 2
    ev = events(journal)
    assert ev.index("emergency_stop_pending") < ev.index("emergency_stop_done")


class RealtimeBroker(SimBroker):
    realtime = True

    def __init__(self, cfg):
        super().__init__(cfg)
        self.sleeps = []

    async def sleep(self, seconds):
        self.sleeps.append(seconds)
        Path("STOP.txt").write_text("stop")


def test_f5_kill_switch_seen_within_five_seconds(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    broker = RealtimeBroker(Config())
    eng, _, _ = make_engine(broker, hold("t"), clock=lambda: broker.now, tmp_path=tmp_path)
    eng.cfg.risk.kill_switch_file = "STOP.txt"
    asyncio.run(eng.run(max_cycles=2))
    assert eng.halted and broker.sleeps == [5]


# ============================================================================= F6 rollover
JULY = lambda h, m=0: datetime(2026, 7, 1, h, m, tzinfo=timezone.utc)  # noqa: E731


def test_f6_rollover_follows_new_york_time():
    cfg = Config()
    assert not market_open(JULY(21), cfg)[0]                                           # 17h EDT
    assert not market_open(datetime(2026, 12, 2, 22, 0, tzinfo=timezone.utc), cfg)[0]  # 17h EST
    assert market_open(JULY(22), cfg)[0]                                               # 18h EDT


def test_f6_old_config_legacy_range_migrated_custom_ranges_kept():
    cfg = Config.model_validate({"market": {"no_trade_utc": ["21:45-22:15", "12:00-12:30"]}})
    assert market_open(JULY(22), cfg)[0]
    assert not market_open(JULY(12, 15), cfg)[0]


def test_f6_explicit_rollover_ny_keeps_every_utc_range():
    cfg = Config.model_validate({"market": {"rollover_ny": "16:45-17:15", "no_trade_utc": ["21:45-22:15"]}})
    assert not market_open(JULY(22), cfg)[0], "plage UTC voulue par l'utilisateur supprimée"
    assert not market_open(JULY(21), cfg)[0]


def test_f6_existing_style_config_file_migrates(tmp_path):
    p = tmp_path / "config.yaml"  # même section market que le config.yaml d'origine, sans dépendre de lui
    p.write_text('mode: paper\ndry_run: true\nmarket:\n  symbols: [EURUSD]\n  bar_size: "5 mins"\n'
                 '  no_trade_utc: ["21:45-22:15"]\n  friday_close_utc: "20:30"\n', encoding="utf-8")
    cfg = load_config(p)
    assert market_open(JULY(22), cfg)[0] and not market_open(JULY(21), cfg)[0]


def test_f6_missing_timezone_blocks_trading(monkeypatch):
    monkeypatch.setattr(engine_mod, "NEW_YORK", None)
    ok, why = market_open(JULY(10), Config())
    assert not ok and "tzdata" in why


# ============================================================================= F7 prix et niveaux envoyés
EURUSD = dict(bid=1.08, ask=1.08008, pip=0.0001, tick=0.00005, quote_to_eur=1 / 1.08004, base_to_eur=1.0)
NAN = float("nan")


def plan(d, **kw):
    return RiskManager(RiskCfg()).plan(d, AccountState(1000, 1000, 0, 0), **dict(EURUSD, **kw))


@pytest.mark.parametrize("bad", [
    dict(ask=0.0), dict(bid=NAN), dict(bid=1.09), dict(quote_to_eur=0.0), dict(quote_to_eur=NAN),
    dict(base_to_eur=-1.0), dict(tick=0.0), dict(pip=float("inf")),
], ids=["ask_nul", "bid_nan", "bid_sup_ask", "conversion_nulle", "conversion_nan", "base_negative",
        "pas_nul", "pip_infini"])
def test_f7_invalid_price_input_rejected(bad):
    p, why = plan(buy(), **bad)
    assert p is None and why == "prix ou conversion invalide"


def test_f7_coarse_tick_collapsing_stop_is_rejected_without_crash():
    p, why = plan(buy(sl=20, tp=30), tick=0.01)
    assert p is None and why == "niveaux invalides après arrondi au pas de cotation"


def test_f7_sell_with_negative_target_rejected():
    p, why = plan(sell(sl=20, tp=12000))  # objectif à -0,12005
    assert p is None and why == "niveaux invalides après arrondi au pas de cotation"


def test_f7_infinite_target_rejected_without_overflow():
    p, why = plan(buy(sl=20, tp=float("inf")))
    assert p is None and why == "valeurs de l'IA non finies"


def test_f7_reward_risk_checked_on_rounded_levels():
    p, why = plan(buy(sl=10.6, tp=12.72), tick=0.0001)  # 1,2 demandé, 13/11 = 1,18 après arrondi
    assert p is None and why.startswith("rapport gain/risque arrondi"), (p, why)


@pytest.mark.parametrize("conv", [1e-6, 0.5, 2.0], ids=["1e-6", "moitie", "double"])
def test_f7_conversion_inconsistent_with_pair_price_rejected(conv):
    p, why = plan(buy(), quote_to_eur=conv)
    assert p is None and why == "conversions de devises incohérentes avec le prix"


def test_f7_valid_jpy_pair_still_accepted():
    usdjpy = dict(bid=150.0, ask=150.008, pip=0.01, tick=0.005, quote_to_eur=1 / (1.08 * 150.004), base_to_eur=1 / 1.08)
    p, why = RiskManager(RiskCfg()).plan(buy(), AccountState(1000, 1000, 0, 0), **usdjpy)
    assert why == "ok" and p.risk_eur <= 5.0 + 0.01
