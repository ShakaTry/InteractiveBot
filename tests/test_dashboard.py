import asyncio
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    # app sets its working directory on import; restore pytest's directory.
    with monkeypatch.context() as setup:
        setup.chdir(tmp_path)
        setup.syspath_prepend(str(Path(__file__).resolve().parents[1]))
        import app

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 5, 9, 30, 45, tzinfo=timezone.utc).astimezone(tz)

    monkeypatch.setattr(app, "datetime", FixedClock)
    view = SimpleNamespace(
        status_path=tmp_path / "status.json",
        stop_file=tmp_path / "STOP.txt",
        running=lambda: False,
        state_lbl=Mock(),
        start_btn=Mock(),
        t_equity=(Mock(), Mock()),
        t_pnl=(Mock(), Mock()),
        t_pos=(Mock(), Mock()),
        dec_tree=Mock(),
        ord_tree=Mock(),
        q=lambda *args: [],
        _fill=Mock(),
        _chart=Mock(),
        _log=Mock(),
    )
    view._refresh_status = lambda: app.App._refresh_status(view)
    return app.App, view


def write_report(view, stamp):
    view.status_path.write_text(json.dumps({
        "ts": stamp,
        "equity_eur": 1001,
        "day_start_eur": 1000,
        "day_pnl_eur": 1,
        "trades_today": 5,
        "positions": {"EURUSD": 100},
        "note": "note du bot",
    }), encoding="utf-8")


@pytest.mark.parametrize(("stamp", "date"), [
    ("2026-12-05T09:30:45+00:00", "05/12/2026"),
    ("2026-12-04T10:30:45+01:00", "04/12/2026"),
], ids=["aujourd-hui", "veille-meme-heure-utc"])
def test_counter_uses_report_date(dashboard, stamp, date):
    app_class, view = dashboard
    write_report(view, stamp)
    app_class._refresh(view)
    view.t_pnl[1].config.assert_called_once_with(
        text=f"5 transaction(s)\nRelevé {date} 09:30:45 UTC",
    )


@pytest.mark.parametrize("failure", ["permissions", "json-tronque"])
def test_failed_read_clears_previous_report_and_recovers(dashboard, monkeypatch, failure):
    app_class, view = dashboard
    stamp = "2026-12-05T09:30:45+00:00"
    write_report(view, stamp)
    app_class._refresh(view)
    assert view.t_pnl[0].config.call_args.kwargs["text"] == "+1.00 €"

    with monkeypatch.context() as failed_read:
        if failure == "permissions":
            failed_read.setattr(Path, "read_text", Mock(side_effect=PermissionError))
        else:
            view.status_path.write_text('{"ts":', encoding="utf-8")
        app_class._refresh(view)

    for value, subtitle in (view.t_equity, view.t_pnl, view.t_pos):
        assert value.config.call_args.kwargs["text"] == "—"
    view.t_equity[1].config.assert_called_with(text="")
    view.t_pos[1].config.assert_called_with(text="")
    view.t_pnl[1].config.assert_called_with(text="Relevé indisponible")
    assert view.state_lbl.config.call_args.kwargs["text"] == "○ arrêté"

    write_report(view, stamp)
    app_class._refresh(view)
    view.t_pnl[1].config.assert_called_with(text="5 transaction(s)\nRelevé 05/12/2026 09:30:45 UTC")


def test_report_keeps_counter_day_when_publication_crosses_midnight(tmp_path):
    from bot.config import Config
    from bot.engine import Engine

    cycle_start = datetime(2026, 12, 5, 23, 59, 59, tzinfo=timezone.utc)
    clock = Mock(return_value=cycle_start)
    cfg = Config()
    cfg.journal.sqlite_path = str(tmp_path / "journal.sqlite")
    cfg.risk.kill_switch_file = str(tmp_path / "STOP.txt")

    async def position(symbol):
        clock.return_value = cycle_start + timedelta(seconds=2)
        return 0

    broker = SimpleNamespace(
        equity_eur=AsyncMock(return_value=1000),
        open_positions=AsyncMock(return_value={}),
        position=position,
    )
    engine = Engine(cfg, broker, Mock(), Mock(), clock=clock)
    engine.day = cycle_start.date()
    engine.day_start_equity = 1000
    engine.trades_today = 5
    asyncio.run(engine.cycle())
    status = json.loads((tmp_path / "status.json").read_text(encoding="utf-8"))
    assert status["ts"] == "2026-12-05T23:59:59+00:00"
    assert status["trades_today"] == 5
