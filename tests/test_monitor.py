"""Surveillance : reprise, limites, arrêt propre, listes."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path

import pytest
from conftest import Clock, FakeProvider, confirmed

import monitor as monitor_module
from config import Settings
from errors import MonitorAlreadyRunning, ProviderNetworkError, ProviderRateLimited
from importers import NewCandidate
from models import Status
from monitor import Monitor
from storage import UsernameStorage
from verification import CheckService, VerificationEngine


def make(
    storage: UsernameStorage,
    provider: FakeProvider | None,
    clock: Clock,
    lists: tuple[Path, ...] = (),
) -> Monitor:
    svc = CheckService(storage, VerificationEngine(provider, 1), Settings(), clock=clock)

    async def instant_pause(seconds: float) -> bool:
        clock.now += max(0.0, seconds)
        return svc.stop.is_set()

    svc.pause = instant_pause  # type: ignore[method-assign]
    return Monitor(svc, lists)


def add(storage: UsernameStorage, *names: str) -> None:
    storage.add_candidates(
        [NewCandidate(n, 90 - i) for i, n in enumerate(names)], source="t", at=0
    )


def run_states(db_path: str) -> list[str]:
    conn = sqlite3.connect(db_path)
    rows = [r[0] for r in conn.execute("SELECT state FROM runs ORDER BY id")]
    conn.close()
    return rows


def test_without_method_only_lists_are_synced(
    storage: UsernameStorage, clock: Clock, tmp_path: Path
) -> None:
    watched = tmp_path / "liste.txt"
    watched.write_text("nova\nluna\n", encoding="utf-8")
    report = asyncio.run(make(storage, None, clock, (watched,)).run())
    assert (report.automatic, report.added, report.checked) == (False, 2, 0)
    assert storage.get("nova").last_checked_at is None


def test_checks_by_priority(storage: UsernameStorage, clock: Clock) -> None:
    add(storage, "first", "second")
    provider = FakeProvider(lambda _: confirmed(Status.TAKEN))
    report = asyncio.run(make(storage, provider, clock).run(once=True))
    assert provider.calls == ["first", "second"]
    assert report.by_status == {Status.TAKEN: 2}


def test_network_error_does_not_stop_monitoring(storage: UsernameStorage, clock: Clock) -> None:
    add(storage, "first", "second")
    provider = FakeProvider(
        lambda n: ProviderNetworkError("x") if n == "first" else confirmed(Status.TAKEN)
    )
    report = asyncio.run(make(storage, provider, clock).run(once=True))
    assert report.by_status == {Status.ERROR: 1, Status.TAKEN: 1}
    assert len(storage.errors("first")) == 1


def test_rate_limit_stops_the_batch(storage: UsernameStorage, clock: Clock) -> None:
    add(storage, "first", "second", "third")
    provider = FakeProvider(lambda _: ProviderRateLimited(500))
    asyncio.run(make(storage, provider, clock).run(once=True))
    assert provider.calls == ["first"]
    assert storage.get("second").last_checked_at is None


def test_loop_waits_for_the_rate_limit(storage: UsernameStorage, clock: Clock) -> None:
    add(storage, "first", "second")
    start = clock()
    times: list[float] = []
    monitor: Monitor

    def behaviour(_: str) -> object:
        times.append(clock() - start)
        if len(times) == 1:
            return ProviderRateLimited(500)
        monitor.service.stop.set()
        return confirmed(Status.TAKEN)

    monitor = make(storage, FakeProvider(behaviour), clock)
    report = asyncio.run(monitor.run())
    assert times[0] == 0 and times[1] >= 500
    assert report.stopped


def test_resume_does_not_redo_finished_work(db_path: str, clock: Clock) -> None:
    class Crash(BaseException):
        pass

    with UsernameStorage(db_path) as store:
        add(store, "first", "second", "third")
        crashing = FakeProvider(
            lambda n: Crash() if n == "second" else confirmed(Status.TAKEN)
        )
        with pytest.raises(Crash):
            asyncio.run(make(store, crashing, clock).run(once=True))
    assert run_states(db_path) == ["FAILED"]

    with UsernameStorage(db_path) as store:
        provider = FakeProvider(lambda _: confirmed(Status.TAKEN))
        asyncio.run(make(store, provider, clock).run(once=True))
        assert provider.calls == ["second", "third"]


def test_killed_run_is_reported_on_resume(db_path: str, clock: Clock) -> None:
    with UsernameStorage(db_path) as store:
        store.start_run(clock())  # processus tué : jamais terminé
    clock.now += 120
    with UsernameStorage(db_path) as store:
        report = asyncio.run(make(store, None, clock).run())
        assert report.resumed_after_interruption
    assert run_states(db_path) == ["INTERRUPTED", "COMPLETED"]


def test_second_monitor_is_refused_unless_forced(storage: UsernameStorage, clock: Clock) -> None:
    storage.start_run(clock())
    with pytest.raises(MonitorAlreadyRunning):
        asyncio.run(make(storage, None, clock).run())
    asyncio.run(make(storage, None, clock).run(force=True))


def test_clean_stop(db_path: str, clock: Clock) -> None:
    with UsernameStorage(db_path) as store:
        add(store, "first", "second")
        monitor: Monitor

        def behaviour(_: str) -> object:
            monitor.service.stop.set()
            return confirmed(Status.TAKEN)

        provider = FakeProvider(behaviour)
        monitor = make(store, provider, clock)
        report = asyncio.run(monitor.run())
        assert report.stopped and provider.calls == ["first"]
        assert store.get("first").status is Status.TAKEN
    assert run_states(db_path) == ["STOPPED"]


def test_replaced_monitor_stops(
    storage: UsernameStorage, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(monitor_module, "HEARTBEAT_SECONDS", 0.01)

    async def scenario() -> bool:
        monitor = make(storage, FakeProvider(lambda _: None), clock)

        async def wait_for_stop(_seconds: float) -> bool:
            async with asyncio.timeout(5):
                return await monitor.service.stop.wait()

        monitor.service.pause = wait_for_stop  # type: ignore[method-assign]
        task = asyncio.create_task(monitor.run())
        await asyncio.sleep(0.03)
        storage.start_run(clock(), force=True)
        return (await task).stopped

    assert asyncio.run(scenario())


def test_bad_list_is_reported_without_stopping(
    storage: UsernameStorage, clock: Clock, tmp_path: Path
) -> None:
    good = tmp_path / "ok.txt"
    good.write_text("nova", encoding="utf-8")
    report = asyncio.run(make(storage, None, clock, (tmp_path / "absent.txt", good)).run())
    assert report.added == 1 and len(report.list_errors) == 1


def test_removed_candidate_is_not_restored_by_a_list(
    storage: UsernameStorage, clock: Clock, tmp_path: Path
) -> None:
    watched = tmp_path / "l.txt"
    watched.write_text("nova", encoding="utf-8")
    asyncio.run(make(storage, None, clock, (watched,)).run())
    storage.remove("nova")
    asyncio.run(make(storage, None, clock, (watched,)).run())
    assert storage.list_candidates() == []
