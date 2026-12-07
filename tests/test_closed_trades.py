import asyncio
import sqlite3
import sys
from contextlib import closing
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from eventkit import Event
from ib_async import CommissionReport, Execution, Fill, Forex

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import run_bot
from bot.broker import IbkrBroker, SimBroker
from bot.closed_trades import PaperOrder, new_bracket_id, order_reference
from bot.config import Config
from bot.journal import Journal
from bot.risk import OrderPlan


STAMP = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
PAPER = "DU_TEST"


def execution(exec_id, minute, side, quantity, price, order=None, *, fee=None, currency="EUR",
              pair="EURUSD", account=PAPER, order_id=0, client_id=0, cumulative=None):
    timestamp = STAMP + timedelta(minutes=minute)
    ex = Execution(
        execId=exec_id, time=timestamp, acctNumber=account, side=side,
        shares=Decimal(quantity), price=Decimal(price), orderRef=order.order_ref if order else "",
        orderId=order.order_id if order else order_id, clientId=order.client_id if order else client_id,
        permId=10_000 + (order.order_id if order else order_id),
        cumQty=Decimal(cumulative) if cumulative is not None else None,
    )
    report = CommissionReport() if fee is None else CommissionReport(
        execId=exec_id, commissionAndFees=Decimal(fee), currency=currency,
    )
    return Fill(Forex(pair), ex, report, timestamp)


def paper_bracket(journal, pair="EURUSD"):
    bracket_id = new_bracket_id()
    orders = {}
    for number, reason in enumerate(("entrée", "objectif", "stop", "fermeture forcée"), start=7):
        parent_id = 7 if reason in ("objectif", "stop") else 0
        orders[reason] = PaperOrder(17, number, parent_id, order_reference(bracket_id, reason), bracket_id, reason)
    journal.register_paper_orders(PAPER, pair, list(orders.values()))
    return orders


@pytest.fixture
def journal(tmp_path):
    journal = Journal(str(tmp_path / "test.sqlite"))
    with closing(journal.db):
        yield journal


def recorder(journal, fills):
    broker = IbkrBroker.__new__(IbkrBroker)
    broker.account = PAPER
    broker.journal = journal
    broker._recorded_fills = {}
    broker.ib = Mock()
    broker.ib.fills.side_effect = lambda: fills
    broker.ib.positions.return_value = []
    # Lot risque : état de connexion vérifié, codes d'erreur IBKR suivis, positions relues avant une sortie.
    broker.synced = broker.link_ok = True
    broker.ib.errorEvent = Event()
    broker.ib.reqPositionsAsync = AsyncMock(return_value=[])
    broker.ib.reqAllOpenOrdersAsync = AsyncMock(return_value=[])
    return broker


def test_connect_twice_subscribes_to_each_event_once(journal):
    broker = recorder(journal, [])
    broker.cfg = Config()
    broker._listening_for_fills = False
    broker.ib.connectAsync = AsyncMock()
    broker.ib.managedAccounts.return_value = [PAPER]
    broker.ib.execDetailsEvent = Event()
    broker.ib.commissionReportEvent = Event()
    broker._record_executions = Mock(wraps=broker._record_executions)

    async def exercise():
        await broker.connect()
        await broker.connect()
        broker._record_executions.reset_mock()
        broker.ib.execDetailsEvent.emit(None, None)
        broker.ib.commissionReportEvent.emit(None, None, None)
        assert broker._record_executions.call_count == 2

        await broker.disconnect()
        broker._record_executions.reset_mock()
        broker.ib.execDetailsEvent.emit(None, None)
        broker.ib.commissionReportEvent.emit(None, None, None)
        broker._record_executions.assert_not_called()

    asyncio.run(exercise())


def test_paper_closes_once_with_partial_fills_late_fees_and_restart(tmp_path):
    db_path = str(tmp_path / "paper.sqlite")
    journal = Journal(db_path)
    orders = paper_bracket(journal)
    first = execution("entry-a.01", 0, "BOT", "600", "1.10", orders["entrée"], fee="0.60", cumulative="600")
    second = execution("entry-b.01", 1, "BOT", "400", "1.12", orders["entrée"], fee="0.40", cumulative="1000")
    partial = execution("exit-a.01", 2, "SLD", "500", "1.13", orders["objectif"], fee="0.50", cumulative="500")
    last = execution("exit-b.01", 3, "SLD", "500", "1.15", orders["objectif"], cumulative="1000")
    foreign = execution("other.01", 1, "SLD", "1000", "1.50", account="DU_OTHER")
    fills = [partial, first, foreign, second]
    with closing(journal.db) as db:
        broker = recorder(journal, fills)
        broker._record_executions()
        assert db.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)
        assert db.execute("SELECT COUNT(*) FROM paper_fills").fetchone() == (3,)

    journal = Journal(db_path)
    with closing(journal.db) as db:
        fills[:] = [last, partial]
        broker = recorder(journal, fills)
        broker._record_executions()
        broker._record_executions()
        assert db.execute("SELECT pnl_eur, valuation FROM closed_trades").fetchall() == [(None, "indisponible")]
        last.commissionReport.execId = last.execution.execId
        last.commissionReport.commissionAndFees = Decimal("1.15")
        last.commissionReport.currency = "USD"
        broker._record_executions()
        data = db.execute(
            "SELECT side, units, entry_price, exit_price, reason, fee_eur, pnl_eur, valuation, entry_time, exit_time FROM closed_trades"
        ).fetchall()
        assert len(data) == 1
        side, units, entry, exit_, reason, fee, pnl, valuation, opened, closed = data[0]
        assert (side, units, entry, exit_, reason, fee, pnl, valuation) == (
            "BUY", 1000, 1.108, 1.14, "objectif", 2.50, 25.57, "conversion estimée",
        )
        assert datetime.fromisoformat(opened) == STAMP
        assert datetime.fromisoformat(closed) == STAMP + timedelta(minutes=3)


def test_paper_short_and_corrected_execution(journal):
    orders = paper_bracket(journal, "GBPEUR")
    close = orders["fermeture forcée"]
    entry = execution("short.01", 0, "SLD", "100", "0.85", orders["entrée"], fee="0", pair="GBPEUR")
    original = execution("close.01", 1, "BOT", "100", "0.86", close, fee="1", pair="GBPEUR")
    revision = execution("close.02", 1, "BOT", "100", "0.83", close, fee="0.50", pair="GBPEUR")
    fills = [entry, original]
    broker = recorder(journal, fills)
    broker._record_executions()
    assert journal.db.execute("SELECT pnl_eur FROM closed_trades").fetchall() == [(-2,)]
    fills.append(revision)
    broker._record_executions()
    recorder(journal, [original])._record_executions()
    assert journal.db.execute("SELECT side, reason, pnl_eur, valuation FROM closed_trades").fetchall() == [
        ("SELL", "fermeture forcée", 1.50, "exécutions"),
    ]


def test_paper_missing_conversion_produces_no_net_result(journal):
    orders = paper_bracket(journal, "USDJPY")
    fills = [
        execution("open.01", 0, "BOT", "100", "150", orders["entrée"], fee="0", pair="USDJPY"),
        execution("close.01", 1, "SLD", "100", "149", orders["stop"], fee="0", pair="USDJPY"),
    ]
    recorder(journal, fills)._record_executions()
    assert journal.db.execute("SELECT fee_eur, pnl_eur, valuation FROM closed_trades").fetchall() == [
        (0, None, "indisponible"),
    ]


@pytest.mark.parametrize("reason", ["stop", "objectif", "durée max", "fermeture forcée", "kill switch"])
def test_simulation_records_closing_reason_and_net(journal, reason):
    broker = SimBroker(Config(), journal=journal)
    symbol = "EURUSD"
    plan = OrderPlan(action="BUY", units=1000, entry_limit=1.1, stop_loss=1.09, take_profit=1.12, risk_eur=3, notional_eur=1000)
    asyncio.run(broker.place_bracket(symbol, plan))
    opened = broker.now
    broker.now += timedelta(minutes=10)
    if reason == "stop":
        broker._check_exits(symbol, 1.1, 1.09)
    elif reason == "objectif":
        broker._check_exits(symbol, 1.12, 1.1)
    else:
        asyncio.run(broker.close_all(reason=reason))
    asyncio.run(broker.close_all())
    [row] = journal.db.execute(
        "SELECT mode, symbol, side, units, entry_price, entry_time, exit_time, reason, fee_eur, pnl_eur, valuation FROM closed_trades"
    )
    assert row == (
        "sim", symbol, "BUY", 1000, 1.1, opened.isoformat(), broker.now.isoformat(),
        reason, broker.cfg.risk.round_trip_fee_eur, broker.trades[0]["pnl"], "simulé",
    )


def test_report_counts_only_valued_trades_and_correct_mode(journal, capsys):
    for identifier, pnl, valuation, mode in (
        ("gain", 10, "conversion estimée", "paper"),
        ("perte", -4, "exécutions", "paper"),
        ("neutre", 0, "exécutions", "paper"),
        ("inconnu", None, "indisponible", "paper"),
        ("simulation", 99, "simulé", "sim"),
    ):
        journal.closed_trade((mode, PAPER, identifier, "EURUSD", "BUY", 100, 1, "", 1, "",
                              "stop", 0, pnl, valuation))
    run_bot.report_closed_trades(journal.db, "paper")
    output = capsys.readouterr().out
    assert "Trades : 4 (1 sans résultat net, 1 avec conversion estimée)" in output
    assert "Taux de réussite : 33.3 % (1/3)" in output
    assert "Gain moyen : +10.00 EUR" in output
    assert "Perte moyenne : -4.00 EUR" in output


def test_legacy_journal_is_readable_without_migration_and_upgrades_on_write(tmp_path, capsys):
    path = tmp_path / "journal historique.sqlite"
    with closing(sqlite3.connect(path)) as db:
        db.executescript(
            "CREATE TABLE decisions(action TEXT); INSERT INTO decisions VALUES ('BUY');"
            "CREATE TABLE orders(order_id TEXT); CREATE TABLE equity(ts TEXT, equity_eur REAL);"
            "CREATE TABLE api_costs(ts TEXT, cost_usd REAL);"
        )
    before = path.read_bytes()
    run_bot.report(str(path), "paper")
    assert "Aucun historique des clôtures" in capsys.readouterr().out
    assert path.read_bytes() == before
    with closing(Journal(str(path)).db) as upgraded:
        assert upgraded.execute("SELECT action FROM decisions").fetchall() == [("BUY",)]
        assert upgraded.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)



def test_same_timestamp_uses_bracket_identity_not_execution_key(journal):
    orders = paper_bracket(journal)
    fills = [
        execution("a-exit.01", 0, "SLD", "100", "1.15", orders["objectif"], fee="0", cumulative="100"),
        execution("z-entry.01", 0, "BOT", "100", "1.10", orders["entrée"], fee="0", cumulative="100"),
    ]
    recorder(journal, fills)._record_executions()
    assert journal.db.execute("SELECT trade_id, units, reason, pnl_eur FROM closed_trades").fetchall() == [
        (orders["entrée"].bracket_id, 100, "objectif", 4.35),
    ]


def test_manual_round_trip_is_flagged_and_never_credited_to_bot(journal, capsys):
    orders = paper_bracket(journal)
    fills = [
        execution("manual-entry.01", 0, "BOT", "1000", "1.10", fee="0"),
        execution("bot-entry.01", 1, "BOT", "1000", "1.10", orders["entrée"], fee="0"),
        execution("manual-exit.01", 2, "SLD", "1000", "1.15", fee="0"),
    ]
    recorder(journal, fills)._record_executions()
    assert journal.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)
    assert journal.paper_bracket_for_close(PAPER, "EURUSD", 1000) is None
    run_bot.report_closed_trades(journal.db, "paper")
    assert "Sortie possible sans lien vérifié" in capsys.readouterr().out


@pytest.mark.parametrize("changed", ["client", "order", "parent"])
def test_stop_requires_registered_identity_and_correct_parent(journal, changed):
    orders = paper_bracket(journal)
    stop = orders["stop"]
    if changed == "client":
        stop = stop._replace(client_id=18)
    elif changed == "order":
        stop = stop._replace(order_id=92)
    else:
        stop = stop._replace(parent_id=99, order_id=92)
        journal.register_paper_orders(PAPER, "EURUSD", [stop])
    fills = [
        execution("entry.01", 0, "BOT", "1000", "1.10", orders["entrée"], fee="0"),
        execution("foreign-stop.01", 1, "SLD", "1000", "1.08", stop, fee="0"),
    ]
    recorder(journal, fills)._record_executions()
    assert journal.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)
    assert journal.db.execute("SELECT COUNT(*) FROM paper_reconciliation_alerts").fetchone() == (1,)


def test_outstanding_reconnect_gap_clears_after_late_exit(journal):
    orders = paper_bracket(journal)
    entry = execution("entry.01", 0, "BOT", "100", "1.10", orders["entrée"], fee="0", cumulative="100")
    exit_fill = execution("exit.01", 1, "SLD", "100", "1.15", orders["objectif"], fee="0", cumulative="100")
    recorder(journal, [entry])._record_executions()
    broker = recorder(journal, [])
    broker._check_execution_coverage()
    assert journal.db.execute("SELECT alert_key FROM paper_reconciliation_alerts").fetchall() == [("snapshot",)]
    assert journal.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)
    # A later API batch delivers the missing exit; the durable entry and order identity still match.
    recorder(journal, [exit_fill])._record_executions()
    assert journal.db.execute("SELECT pnl_eur FROM closed_trades").fetchall() == [(4.35,)]
    assert journal.db.execute("SELECT alert_key FROM paper_reconciliation_alerts").fetchall() == [("snapshot",)]
    broker._check_execution_coverage()
    assert journal.db.execute("SELECT COUNT(*) FROM paper_reconciliation_alerts").fetchone() == (0,)


def test_exit_before_entry_delivery_and_missing_partial_after_reconnect(journal):
    orders = paper_bracket(journal)
    entry = execution("entry.01", 0, "BOT", "100", "1.10", orders["entrée"], fee="0", cumulative="100")
    early = execution("early.01", 1, "SLD", "50", "1.14", orders["objectif"], fee="0", cumulative="50")
    late = execution("late.01", 2, "SLD", "50", "1.16", orders["objectif"], fee="0", cumulative="100")
    recorder(journal, [late])._record_executions()
    assert journal.db.execute("SELECT detail FROM paper_reconciliation_alerts").fetchone()[0].endswith("entrée manquante")
    recorder(journal, [entry])._record_executions()
    assert "quantité cumulée" in journal.db.execute("SELECT detail FROM paper_reconciliation_alerts").fetchone()[0]
    assert journal.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)
    recorder(journal, [early, late])._record_executions()
    assert journal.db.execute("SELECT pnl_eur FROM closed_trades").fetchall() == [(4.35,)]
    assert journal.db.execute("SELECT COUNT(*) FROM paper_reconciliation_alerts").fetchone() == (0,)


def test_broker_registers_bracket_and_explicit_close_before_dispatch(journal):
    from ib_async import LimitOrder, StopOrder

    con = Forex("EURUSD")
    broker = recorder(journal, [])
    broker.cfg = Config()
    broker.dry_run = False
    broker._contract = AsyncMock(return_value=con)
    broker.position = AsyncMock(return_value=100)
    broker.ib.openTrades.return_value = []
    broker.ib.client.getReqId.return_value = 10
    broker.ib.bracketOrder.return_value = (
        LimitOrder("BUY", 100, 1.10, orderId=7),
        LimitOrder("SELL", 100, 1.15, orderId=8, parentId=7),
        StopOrder("SELL", 100, 1.08, orderId=9, parentId=7),
    )

    def assert_registered(contract, order):
        assert contract is con
        assert journal.db.execute(
            "SELECT 1 FROM paper_orders WHERE order_id=? AND order_ref=?", (order.orderId, order.orderRef),
        ).fetchone() == (1,)

    broker.ib.placeOrder.side_effect = assert_registered
    plan = OrderPlan("BUY", 100, 1.10, 1.08, 1.15, 2, 100)
    asyncio.run(broker.place_bracket("EURUSD", plan))
    [entry] = journal.db.execute(
        "SELECT client_id, order_id, parent_id, order_ref, bracket_id, reason FROM paper_orders WHERE reason='entrée'"
    )
    entry = PaperOrder(*entry)
    broker.ib.fills.side_effect = lambda: [
        execution("entry.01", 0, "BOT", "100", "1.10", entry, fee="0")
    ]
    asyncio.run(broker.close("EURUSD", reason="kill switch"))
    assert broker.ib.placeOrder.call_count == 4
    [sent] = journal.db.execute("SELECT order_ref, bracket_id FROM paper_orders WHERE order_id=10")
    assert sent == (order_reference(entry.bracket_id, "kill switch"), entry.bracket_id)


def test_first_prototype_migration_archives_unverifiable_results(tmp_path):
    path = str(tmp_path / "old.sqlite")
    previous = Journal(path)
    with closing(previous.db) as db:
        for mode in ("sim", "paper"):
            previous.closed_trade(
                (mode, PAPER, "old", "EURUSD", "BUY", 100, 1, "", 1, "", "stop", 0, 7, "conversion estimée"),
            )
        db.executescript(
            """DROP TABLE paper_fills;
               CREATE TABLE paper_fills(account TEXT, symbol TEXT, exec_key TEXT, revision INTEGER, time TEXT,
                                       side TEXT, units TEXT, price TEXT, kind TEXT, fee TEXT, fee_currency TEXT,
                                       PRIMARY KEY (account, symbol, exec_key));
               INSERT INTO paper_fills VALUES ('DU_TEST','EURUSD','old',1,'','BUY','100','1.10','entrée','0','EUR');
            """
        )
    for _ in range(2):
        with closing(Journal(path).db) as db:
            assert db.execute("SELECT client_id FROM paper_fills").fetchall() == [(None,)]
            assert db.execute("SELECT alert_key FROM paper_reconciliation_alerts").fetchall() == [("legacy",)]
            assert db.execute("SELECT mode, pnl_eur FROM paper_v1_archive").fetchall() == [("paper", 7)]
            assert db.execute("SELECT mode FROM closed_trades").fetchall() == [("sim",)]



def test_reconnection_commission_refresh_keeps_previously_verified_order_identity(journal):
    orders = paper_bracket(journal)
    entry = execution("entry.01", 0, "BOT", "100", "1.10", orders["entrée"], fee="0", cumulative="100")
    last = execution("exit.01", 1, "SLD", "100", "1.15", orders["objectif"], cumulative="100")
    recorder(journal, [entry, last])._record_executions()
    assert journal.db.execute("SELECT pnl_eur FROM closed_trades").fetchall() == [(None,)]

    replay = execution("exit.01", 1, "SLD", "100", "1.15", fee="1")
    replay.execution.permId = 0
    recorder(journal, [replay])._record_executions()
    assert journal.db.execute("SELECT pnl_eur FROM closed_trades").fetchall() == [(3.35,)]
    assert journal.db.execute(
        "SELECT client_id, order_id, order_ref, cum_units FROM paper_fills WHERE exec_key='exit'"
    ).fetchone() == (17, orders["objectif"].order_id, orders["objectif"].order_ref, "100")



@pytest.mark.parametrize("manual_minute", [1, 2], ids=["avant-le-stop", "meme-horodatage-que-le-stop"])
def test_unmatched_sale_suspends_even_a_quantity_balanced_bracket(journal, capsys, manual_minute):
    orders = paper_bracket(journal)
    fills = [
        execution("entry.01", 0, "BOT", "1000", "1.10", orders["entrée"], fee="0"),
        execution("linked-stop.01", 2, "SLD", "1000", "1.08", orders["stop"], fee="0"),
    ]
    broker = recorder(journal, fills)
    broker._record_executions()
    previously_closed = journal.db.execute("SELECT * FROM closed_trades").fetchone()
    assert previously_closed is not None

    # IBKR peut livrer cette exécution après celle du stop. Son horodatage prévaut.
    fills.append(execution("manual.01", manual_minute, "SLD", "1000", "1.15", fee="0"))
    broker._record_executions()
    assert journal.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)

    # Reconstitue un résultat v2 persisté et une reconnexion sans nouvelle exécution.
    journal.closed_trade(previously_closed)
    broker.ib.positions.return_value = [SimpleNamespace(contract=Forex("EURUSD"), position=Decimal(-1000))]
    broker._check_execution_coverage()
    assert journal.db.execute("SELECT COUNT(*) FROM closed_trades").fetchone() == (0,)
    keys = journal.db.execute("SELECT alert_key FROM paper_reconciliation_alerts ORDER BY alert_key").fetchall()
    assert keys == [("execution:manual",), ("snapshot",)]

    run_bot.report_closed_trades(journal.db, "paper")
    output = capsys.readouterr().out
    assert "Trades : 0" in output
    assert "Taux de réussite : indisponible" in output
    assert "Sortie possible sans lien vérifié" in output
    assert "Écart après connexion" in output


@pytest.mark.parametrize("signed_units", [1000, -1000], ids=["position-longue", "position-courte"])
def test_reconnection_flags_nonzero_broker_position_with_registered_bracket_but_no_fills(journal, signed_units):
    paper_bracket(journal)
    broker = recorder(journal, [])
    broker.ib.positions.return_value = [SimpleNamespace(contract=Forex("EURUSD"), position=Decimal(signed_units))]
    broker._check_execution_coverage()
    assert journal.db.execute("SELECT symbol, alert_key FROM paper_reconciliation_alerts").fetchall() == [
        ("EURUSD", "snapshot"),
    ]

    broker.ib.positions.return_value = []
    broker._check_execution_coverage()
    assert journal.db.execute("SELECT COUNT(*) FROM paper_reconciliation_alerts").fetchone() == (0,)
