import asyncio
import csv
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest
from ib_async import RequestError

import download_history


MINUTE = timedelta(minutes=1)
UTC = timezone.utc


class FrozenDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 2, 16, 33, tzinfo=UTC).astimezone(tz)


class FakeIB:
    connected = False

    def isConnected(self):
        return self.connected

    async def connectAsync(self, *args, **kwargs):
        assert kwargs['readonly']
        self.connected = True

    async def qualifyContractsAsync(self, contract):
        pass

    async def reqHistoricalDataAsync(self, contract, end, duration, *args, **kwargs):
        if duration == "1 D":
            opening = end.replace(hour=22, minute=15)
            if opening > end:
                opening -= timedelta(days=1)
        else:
            assert duration == "28800 S"
            opening = end - timedelta(hours=8)

        bars = []
        while opening < end:
            if not (opening.hour == 22 and opening.minute < 15):
                bars.append(SimpleNamespace(date=opening, open=1, high=1, low=1, close=1))
            opening += MINUTE
        return bars

    def disconnect(self):
        pass


def test_download_recovers_afternoon_between_daily_requests(monkeypatch, tmp_path, capsys):
    async def skip_sleep(seconds):
        pass

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["download_history.py", "--days", "2"])
    monkeypatch.setattr(download_history, "datetime", FrozenDateTime)
    monkeypatch.setattr(download_history, "IB", FakeIB)
    cfg = SimpleNamespace(ibkr=SimpleNamespace(host="unused", port=0, client_id=0))
    monkeypatch.setattr(download_history, "load_config", lambda path: cfg)
    monkeypatch.setattr(download_history.asyncio, "sleep", skip_sleep)

    asyncio.run(download_history.main())

    with Path("data/history/EURUSD.csv").open(newline="", encoding="utf-8") as file:
        times = [datetime.fromisoformat(row["time"]) for row in csv.DictReader(file)]
    assert datetime(2026, 12, 1, 18, tzinfo=UTC) in times, "Séance du 1er décembre à 18:00 UTC absente"
    assert len(times) == len(set(times)) == 2 * (1440 - 15)
    assert "AVERTISSEMENT" not in capsys.readouterr().out


def test_gap_report_ignores_weekend_and_reports_missing_open_minutes(capsys):
    start = datetime(2026, 12, 4, 21, 59, tzinfo=UTC)
    end = datetime(2026, 12, 6, 22, 2, tzinfo=UTC)
    rows = {start.isoformat(): [], (end - MINUTE).isoformat(): []}

    download_history.report_gaps([minute for minute in download_history.open_minutes(start, end) if minute.isoformat() not in rows])

    assert capsys.readouterr().out.splitlines() == [
        "AVERTISSEMENT : 1 minute(s) manquante(s) de 2026-12-06T22:00:00+00:00 "
        "à 2026-12-06T22:00:00+00:00 (inclus)."
    ]

def configure_download(monkeypatch, tmp_path, client):
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    delays = []

    async def record_sleep(seconds):
        delays.append(seconds)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["download_history.py", "--days", "1"])
    monkeypatch.setattr(download_history, "datetime", FrozenDateTime)
    monkeypatch.setattr(download_history, "IB", lambda: client)
    cfg = SimpleNamespace(ibkr=SimpleNamespace(host="unused", port=0, client_id=0))
    monkeypatch.setattr(download_history, "load_config", lambda path: cfg)
    monkeypatch.setattr(download_history.asyncio, "sleep", record_sleep)
    path = Path("data/history/EURUSD.csv")
    path.parent.mkdir(parents=True)
    path.write_bytes(b"time,open,high,low,close\n2026-12-01T18:00:00+00:00,1,1,1,1\n")
    return path, delays


@pytest.mark.parametrize("partial", [False, True])
def test_exhausted_retries_keep_previous_csv(monkeypatch, tmp_path, partial):
    class MissingBars(FakeIB):
        async def reqHistoricalDataAsync(self, *args, **kwargs):
            if partial:
                return (await super().reqHistoricalDataAsync(*args, **kwargs))[1:]
            return []

    path, delays = configure_download(monkeypatch, tmp_path, MissingBars())
    previous = path.read_bytes()
    try:
        with pytest.raises(RuntimeError, match="Historique incomplet"):
            asyncio.run(download_history.main())
    finally:
        assert path.read_bytes() == previous
    assert delays == [15, 30]


@pytest.mark.parametrize("error", [RequestError(1, 162, "pacing violation"), ConnectionError("Socket disconnect")])
def test_retry_same_window_after_tws_error(monkeypatch, tmp_path, error):
    class Interrupted(FakeIB):
        def __init__(self):
            self.ends = []
            self.connections = 0

        async def connectAsync(self, *args, **kwargs):
            await super().connectAsync(*args, **kwargs)
            self.connections += 1
            self.connected = True

        def isConnected(self):
            return self.connected

        async def reqHistoricalDataAsync(self, contract, end, *args, **kwargs):
            self.ends.append(end)
            if len(self.ends) == 1:
                if isinstance(error, ConnectionError):
                    self.connected = False
                raise error
            return await super().reqHistoricalDataAsync(contract, end, *args, **kwargs)

    client = Interrupted()
    path, delays = configure_download(monkeypatch, tmp_path, client)
    asyncio.run(download_history.main())

    assert client.ends[0] == client.ends[1]
    assert client.connections == (2 if isinstance(error, ConnectionError) else 1)
    assert delays == [15, 2, 2]
    assert len(path.read_bytes().splitlines()) == 1426


def test_atomic_replace_failure_preserves_previous_csv(monkeypatch, tmp_path):
    path, _ = configure_download(monkeypatch, tmp_path, FakeIB())
    previous = path.read_bytes()

    def fail_replace(source, target):
        assert source.parent == path.parent.resolve()
        assert target == path
        assert len(source.read_bytes().splitlines()) == 1426
        assert target.read_bytes() == previous
        raise PermissionError("CSV locked")

    monkeypatch.setattr(Path, "replace", fail_replace)
    try:
        with pytest.raises(PermissionError, match="CSV locked"):
            asyncio.run(download_history.main())
    finally:
        assert path.read_bytes() == previous
    assert list(path.parent.iterdir()) == [path]

class CalendarIB(FakeIB):
    def __init__(self, missing=lambda minute: False, fail_window=None):
        self.missing = missing
        self.fail_window = fail_window
        self.ends = []

    async def reqHistoricalDataAsync(self, contract, end, *args, **kwargs):
        self.ends.append(end)
        if self.fail_window and len(set(self.ends)) == self.fail_window:
            raise RequestError(1, 162, "pacing violation")
        start = end - timedelta(hours=8)
        return [
            SimpleNamespace(date=minute, open=1, high=1, low=1, close=1)
            for minute in download_history.open_minutes(start, end)
            if not self.missing(minute)
        ]


class MondayDateTime(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 12, 7, 16, 33, tzinfo=UTC).astimezone(tz)


@pytest.mark.parametrize("extra_gap", [False, True])
def test_sunday_opening_edge(monkeypatch, tmp_path, capsys, extra_gap):
    first = datetime(2026, 12, 6, 22, tzinfo=UTC)
    until = first + timedelta(minutes=15 + extra_gap)
    path, _ = configure_download(monkeypatch, tmp_path, CalendarIB(lambda minute: first <= minute < until))
    monkeypatch.setattr(download_history, "datetime", MondayDateTime)
    previous = path.read_bytes()
    if extra_gap:
        with pytest.raises(RuntimeError, match="Historique incomplet"):
            asyncio.run(download_history.main())
        assert path.read_bytes() == previous
    else:
        asyncio.run(download_history.main())
        assert any(first.isoformat() in line and "Bord de r" in line
                   for line in capsys.readouterr().out.splitlines() if line.startswith("AVERTISSEMENT"))
        assert until.isoformat().encode() in path.read_bytes()


@pytest.mark.parametrize("listed", [False, True])
def test_exceptional_closure(monkeypatch, tmp_path, capsys, listed):
    first = datetime(2026, 12, 7, 5, tzinfo=UTC)
    path, _ = configure_download(monkeypatch, tmp_path, CalendarIB(lambda minute: minute >= first))
    monkeypatch.setattr(download_history, "datetime", MondayDateTime)
    if listed:
        sys.argv.extend(["--fermeture", "2026-12-07"])
        asyncio.run(download_history.main())
        assert any("Fermeture" in line and "2026-12-07" in line
                   for line in capsys.readouterr().out.splitlines() if line.startswith("AVERTISSEMENT"))
        assert b"2026-12-07T04:59:00+00:00" in path.read_bytes()
    else:
        with pytest.raises(RuntimeError, match="Historique incomplet"):
            asyncio.run(download_history.main())


def test_resume_at_window_205(monkeypatch, tmp_path, capsys):
    first = CalendarIB(fail_window=205)
    path, _ = configure_download(monkeypatch, tmp_path, first)
    sys.argv[-1] = "90"
    previous = path.read_bytes()
    with pytest.raises(RuntimeError, match="Historique incomplet"):
        asyncio.run(download_history.main())
    assert path.read_bytes() == previous
    assert len(first.ends) == 207
    resume = next(line.removeprefix("Cache de reprise : ") for line in capsys.readouterr().out.splitlines()
                  if line.startswith("Cache de reprise : "))
    second = CalendarIB()
    monkeypatch.setattr(download_history, "IB", lambda: second)
    monkeypatch.setattr(download_history, "datetime", MondayDateTime)
    sys.argv.extend(["--reprendre", resume])
    asyncio.run(download_history.main())
    assert second.ends[0] == first.ends[-1]
    assert set(second.ends).isdisjoint(first.ends[:204])
    assert path.read_bytes() != previous


def test_verification_reports_sessions_without_publishing_csv(monkeypatch, tmp_path, capsys):
    path, _ = configure_download(monkeypatch, tmp_path, CalendarIB())
    previous = path.read_bytes()
    sys.argv.append("--verifier")
    asyncio.run(download_history.main())
    output = capsys.readouterr().out
    assert output.count("Séance ") == 3
    assert "2026-12-02T16:32:00+00:00" in output
    assert path.read_bytes() == previous


@pytest.mark.parametrize("alternate", [("beta", 4002), ("alpha", 7497)])
def test_resume_rejects_different_effective_ibkr_endpoint(monkeypatch, tmp_path, capsys, alternate):
    first = CalendarIB(fail_window=2)
    path, _ = configure_download(monkeypatch, tmp_path, first)
    previous = path.read_bytes()
    sys.argv.extend(["--config", "alpha.yaml"])

    def load_config(name):
        host, port = ("alpha", 4002) if name == "alpha.yaml" else alternate
        return SimpleNamespace(ibkr=SimpleNamespace(host=host, port=port, client_id=0))

    monkeypatch.setattr(download_history, "load_config", load_config)
    with pytest.raises(RuntimeError, match="Historique incomplet"):
        asyncio.run(download_history.main())
    resume = next(line.removeprefix("Cache de reprise : ") for line in capsys.readouterr().out.splitlines()
                  if line.startswith("Cache de reprise : "))
    second = CalendarIB()
    monkeypatch.setattr(download_history, "IB", lambda: second)
    sys.argv[-1] = "beta.yaml"
    sys.argv.extend(["--reprendre", resume])
    with pytest.raises(RuntimeError, match="source IBKR"):
        asyncio.run(download_history.main())

    assert not second.ends
    assert path.read_bytes() == previous
    assert Path(resume).is_file()


def test_verification_missing_configuration_reports_config_option(monkeypatch, tmp_path, capsys):
    client = CalendarIB()
    load_config = download_history.load_config
    configure_download(monkeypatch, tmp_path, client)
    monkeypatch.setattr(download_history, "load_config", load_config)
    sys.argv.append("--verifier")
    with pytest.raises(SystemExit) as result:
        asyncio.run(download_history.main())
    assert result.value.code == 2
    assert "config.yaml introuvable" in capsys.readouterr().err
    assert not client.ends


def test_verification_fails_during_fall_clock_change_weekend(monkeypatch, tmp_path, capsys):
    class BeforeSundayOpen(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 1, 21, 59, tzinfo=UTC).astimezone(tz)

    client = CalendarIB()
    path, _ = configure_download(monkeypatch, tmp_path, client)
    previous = path.read_bytes()
    monkeypatch.setattr(download_history, "datetime", BeforeSundayOpen)
    sys.argv.append("--verifier")
    result = asyncio.run(download_history.main())
    assert result == 1
    assert "Aucune s\u00e9ance dans la fen\u00eatre" in capsys.readouterr().err
    assert not client.ends
    assert path.read_bytes() == previous
    assert not list(tmp_path.glob("interactivebot-history-*.sqlite"))
