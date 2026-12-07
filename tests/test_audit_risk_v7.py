"""Audit du risque, lot 7 : une mise à plat persistée est retentée à chaque cycle, sans dépendre du journal
ni du fichier STOP (revue du lot 6). Aucune connexion, aucun ordre réel."""
import asyncio
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot.broker import SimBroker  # noqa: E402
from bot.config import Config  # noqa: E402
from bot.decision import hold  # noqa: E402
from bot.engine import Engine  # noqa: E402
from bot.journal import Journal  # noqa: E402


class Stuck(SimBroker):
    """Mise à plat jamais constatée tant que `flat` est faux."""
    calls, flat = 0, False

    async def close_all(self, *, reason="fermeture forcée"):
        self.calls += 1

    async def is_flat(self):
        return self.flat


def _pending_state(tmp_path, day):
    state = tmp_path / "risk_state.json"
    state.write_text(json.dumps({"day": day, "day_start_equity": 1000, "raw_day_start": 1000, "trades_today": 0,
                                 "halted": True, "flatten_pending": True, "stop_reason": "fichier kill switch présent",
                                 "opened_at": {}}), encoding="utf-8")
    return state


def _restart(tmp_path, monkeypatch, day=None):
    monkeypatch.chdir(tmp_path)
    broker = Stuck(Config())
    broker.cfg.risk.kill_switch_file = str(tmp_path / "STOP.txt")  # absent
    state = _pending_state(tmp_path, day or broker.now.date().isoformat())
    decider = Mock()
    decider.decide.return_value = (hold("t"), None)
    journal = Journal(":memory:")
    eng = Engine(broker.cfg, broker, decider, journal, clock=lambda: broker.now, publish_status=False,
                 state_path=state)
    return eng, broker, journal, decider, state


def _cycle(eng):
    try:
        asyncio.run(eng.cycle())
    except Exception:  # run() consigne l'erreur et continue
        pass


def test_pending_flatten_retried_every_cycle_with_broken_journal_and_no_stop_file(tmp_path, monkeypatch):
    eng, broker, journal, _, _ = _restart(tmp_path, monkeypatch)
    journal.db.close()
    for _ in range(3):
        _cycle(eng)
    assert broker.calls == 3, broker.calls


def test_pending_flatten_retried_when_equity_unavailable(tmp_path, monkeypatch):
    eng, broker, _, _, _ = _restart(tmp_path, monkeypatch)

    async def boom():
        raise ConnectionError("capital indisponible")

    broker.equity_eur = boom
    for _ in range(2):
        _cycle(eng)
    assert broker.calls == 2, broker.calls


def test_lock_from_unconfirmed_flatten_covers_the_day_it_is_confirmed(tmp_path, monkeypatch):
    eng, broker, journal, decider, state = _restart(tmp_path, monkeypatch, day="2026-12-01")
    broker.flat = True
    original = journal.equity
    journal.equity = Mock(side_effect=OSError("journal en panne"))
    _cycle(eng)                       # mise à plat confirmée, mais le cycle s'interrompt avant le changement de jour
    assert not eng.flatten_pending
    journal.equity = original
    restarted = Engine(broker.cfg, broker, decider, journal, clock=lambda: broker.now, publish_status=False,
                       state_path=state)
    asyncio.run(restarted.cycle())
    assert restarted.halted, "verrou perdu au changement de jour"
    decider.decide.assert_not_called()


def test_flatten_confirmed_after_midnight_locks_the_confirmation_day(tmp_path, monkeypatch):
    eng, broker, _, decider, state = _restart(tmp_path, monkeypatch, day="2026-12-07")
    broker.now = datetime(2026, 12, 7, 23, 59, 59, tzinfo=timezone.utc)

    async def confirm_after_midnight():
        broker.now = datetime(2026, 12, 8, 0, 0, 2, tzinfo=timezone.utc)
        return True

    broker.is_flat = confirm_after_midnight
    original_equity = broker.equity_eur
    seen = []

    async def inspect_before_reading_equity():
        seen.append(json.loads(state.read_text(encoding="utf-8")))
        return await original_equity()

    broker.equity_eur = inspect_before_reading_equity
    assert asyncio.run(eng.cycle())
    assert eng.halted and not eng.flatten_pending
    decider.decide.assert_not_called()
    assert seen[0]["flatten_lock_day"] == "2026-12-08"
    assert seen[0]["halted"] and not seen[0]["flatten_pending"]
    assert json.loads(state.read_text(encoding="utf-8"))["day"] == "2026-12-08"

    broker.now = datetime(2026, 12, 9, 0, 0, 2, tzinfo=timezone.utc)
    assert asyncio.run(eng.cycle())
    assert not eng.halted
