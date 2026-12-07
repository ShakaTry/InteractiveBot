"""Audit du risque, lot 6 : une panne du journal SQLite ne doit empêcher ni la persistance de la mise à plat
ni la tentative de liquidation (revue du lot 5). Aucune connexion, aucun ordre réel."""
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.broker import SimBroker  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.decision import hold  # noqa: E402
from bot.engine import Engine  # noqa: E402
from bot.journal import Journal  # noqa: E402


class SpyClose(SimBroker):
    def __init__(self, cfg, state):
        super().__init__(cfg)
        self.state, self.calls, self.on_disk = state, 0, None

    async def close_all(self, *, reason="fermeture forcée"):
        self.calls += 1
        self.on_disk = json.loads(self.state.read_text(encoding="utf-8")) if self.state.exists() else None
        await super().close_all(reason=reason)


def _engine_with_broken_journal(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    state = tmp_path / "risk_state.json"
    broker = SpyClose(Config(), state)
    broker.cfg.risk.kill_switch_file = str(tmp_path / "STOP.txt")
    broker.pos["EURUSD"] = {"units": 1000, "entry": 1.08, "sl": 1.07, "tp": 1.1, "opened": broker.now}
    journal = Journal(":memory:")
    decider = Mock()
    decider.decide.return_value = (hold("t"), None)
    eng = Engine(broker.cfg, broker, decider, journal, clock=lambda: broker.now, publish_status=False,
                 state_path=state)
    journal.db.close()  # toute écriture d'événement lève désormais sqlite3.ProgrammingError
    (tmp_path / "STOP.txt").write_text("stop")
    return eng, broker


def test_journal_failure_does_not_block_pending_flag_or_liquidation(tmp_path, monkeypatch):
    eng, broker = _engine_with_broken_journal(tmp_path, monkeypatch)
    asyncio.run(eng.cycle())
    assert broker.calls == 1, "liquidation non tentée"
    assert broker.on_disk is not None and broker.on_disk["flatten_pending"] is True
    assert not broker.pos


def test_journal_failure_while_reporting_state_write_error_does_not_propagate(tmp_path, monkeypatch):
    eng, broker = _engine_with_broken_journal(tmp_path, monkeypatch)
    monkeypatch.setattr(eng, "_save_state", Mock(side_effect=OSError("disque plein")))
    asyncio.run(eng.cycle())
    assert broker.calls == 1 and not broker.pos and not eng.state_ok
