import asyncio
import json
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import backtest
from bot.broker import IbkrBroker


@pytest.fixture
def replay(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "example.yaml"
    config.write_text("market:\n  bar_size: 5 mins\n", encoding="utf-8")
    history = tmp_path / "bars.csv"
    start = datetime(2026, 12, 1, 8, tzinfo=timezone.utc)
    with history.open("w", encoding="utf-8") as f:
        f.write("time,open,high,low,close\n")
        for i in range(135):
            ts = (start + timedelta(minutes=i)).isoformat()
            f.write(f"{ts},1.08,1.0801,1.0799,1.08\n")
    db = tmp_path / "replay.sqlite"
    monkeypatch.setattr(sys, "argv", ["backtest.py", "--config", str(config), "--csv",
                                      str(history), "--bar-minutes", "1", "--db", str(db)])
    return db


def test_backtest_preserves_previous_outputs(replay):
    replay.write_bytes(b"previous run")
    with pytest.raises(SystemExit):
        backtest.main()
    assert replay.read_bytes() == b"previous run"


def test_backtest_preserves_previous_trade_export(replay):
    export = replay.with_suffix(".trades.json")
    export.write_bytes(b"previous trades")
    with pytest.raises(SystemExit):
        backtest.main()
    assert export.read_bytes() == b"previous trades"
    assert not replay.exists()


def test_backtest_leaves_dashboard_alone(replay):
    status = replay.parent / "data" / "status.json"
    status.parent.mkdir()
    status.write_text("dashboard", encoding="utf-8")
    backtest.main()
    assert status.read_text(encoding="utf-8") == "dashboard"
    assert replay.with_suffix(".trades.json").is_file()


def test_backtest_records_historical_times_and_actual_bar_size(replay):
    backtest.main()
    with sqlite3.connect(replay) as conn:
        rows = conn.execute("SELECT ts, market FROM decisions ORDER BY rowid").fetchall()
    assert rows
    for ts, market in rows:
        data = json.loads(market)
        assert data["bar_size"] == "1 min"
        assert ts.startswith("2026-12-01T")
        recent = data["last_30_bars_[time,o,h,l,c]_pips_vs_last"]
        # Horodatage de bougie = ouverture ; la décision a lieu à sa clôture (1 min plus tard).
        assert recent[-1][0] == (datetime.fromisoformat(ts) - timedelta(minutes=1)).strftime("%H:%M")


@pytest.mark.parametrize("method", ["close", "close_all"])
def test_paper_dry_run_never_cancels_orders(method):
    broker = IbkrBroker.__new__(IbkrBroker)
    broker.dry_run = True
    broker.account = "PAPER"
    contract = SimpleNamespace(conId=1, secType="CASH", symbol="EUR", currency="USD")
    broker._contract = AsyncMock(return_value=contract)
    broker.ib = Mock()
    broker.ib.positions.return_value = [SimpleNamespace(contract=contract, position=100)]
    broker.ib.openTrades.return_value = [SimpleNamespace(contract=contract, order=object())]
    if method == "close":
        asyncio.run(broker.close("EURUSD"))
    else:
        asyncio.run(broker.close_all())
    broker.ib.cancelOrder.assert_not_called()
    broker.ib.reqGlobalCancel.assert_not_called()
    broker.ib.placeOrder.assert_not_called()


@pytest.mark.parametrize("bid,ask", [(-1, -1), (1.09, 1.08), (1.08, float("inf"))])
def test_invalid_broker_quote_is_rejected(bid, ask):
    broker = IbkrBroker.__new__(IbkrBroker)
    broker._contract = AsyncMock()
    broker.ib = Mock()
    broker.ib.reqTickersAsync = AsyncMock(return_value=[SimpleNamespace(bid=bid, ask=ask)])
    with pytest.raises(RuntimeError, match="cotation"):
        asyncio.run(broker.quote("EURUSD"))


def test_model_refusal_records_usage_without_order(tmp_path, monkeypatch):
    from bot.broker import SimBroker
    from bot.config import Config
    from bot.decision import ClaudeDecider
    from bot.engine import Engine
    from bot.journal import Journal

    monkeypatch.chdir(tmp_path)
    cfg = Config()
    broker = SimBroker(cfg)
    decider = ClaudeDecider.__new__(ClaudeDecider)
    decider.cfg = cfg.ai
    decider.client = Mock()
    decider.client.beta.messages.create.return_value = SimpleNamespace(
        stop_reason="refusal", model="test", usage=SimpleNamespace(input_tokens=10, output_tokens=2)
    )
    journal = Journal(":memory:", clock=lambda: broker.now)
    try:
        engine = Engine(cfg, broker, decider, journal, clock=lambda: broker.now, publish_status=False)
        asyncio.run(engine.run(max_cycles=1))
        assert journal.db.execute("SELECT action FROM decisions").fetchall() == [("HOLD",)]
        assert journal.spent_usd("") > 0
        assert journal.db.execute("SELECT COUNT(*) FROM orders").fetchone() == (0,)
    finally:
        journal.db.close()


def test_broker_recovers_after_one_failed_balance_read(tmp_path, monkeypatch):
    from bot.broker import SimBroker
    from bot.config import Config
    from bot.decision import hold
    from bot.engine import Engine
    from bot.journal import Journal

    monkeypatch.chdir(tmp_path)
    cfg = Config()
    broker = SimBroker(cfg)
    broker.equity_eur = AsyncMock(side_effect=[ConnectionError("test"), 1000])
    decider = Mock()
    decider.decide.return_value = hold("test"), None
    journal = Journal(":memory:")
    try:
        engine = Engine(cfg, broker, decider, journal, clock=lambda: broker.now, publish_status=False)
        asyncio.run(engine.run(max_cycles=2))
        assert journal.db.execute("SELECT kind FROM events ORDER BY rowid").fetchall() == [
            ("start",), ("error",), ("stop",)
        ]
        decider.decide.assert_called_once()
        assert journal.db.execute("SELECT COUNT(*) FROM orders").fetchone() == (0,)
    finally:
        journal.db.close()
