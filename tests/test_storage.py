"""Base SQLite : déduplication, statuts, historique, concurrence, migration."""

from __future__ import annotations

import sqlite3
import threading
from pathlib import Path

import pytest

from errors import CandidateNotFound, MonitorAlreadyRunning, StorageError
from importers import NewCandidate
from models import CheckResult, Confirmation, Status
from storage import UsernameStorage


def add(storage: UsernameStorage, *names: str) -> None:
    storage.add_candidates([NewCandidate(n) for n in names], source="test")


def manual(status: Status) -> CheckResult:
    return CheckResult(status, "manuel", confirmed_by=Confirmation.MANUAL)


ERROR = CheckResult(Status.ERROR, "test", "boom")


def test_add_deduplicates_and_normalizes(storage: UsernameStorage) -> None:
    report = storage.add_candidates(
        [NewCandidate("Nova"), NewCandidate(" nova "), NewCandidate("x")], source="test"
    )
    assert report.added == ["nova"]
    assert report.duplicates == ["nova"]
    assert list(report.invalid) == ["x"]
    assert storage.get("NOVA").status is Status.UNKNOWN


def test_keep_invalid(storage: UsernameStorage) -> None:
    storage.add_candidates([NewCandidate("é" * 3)], source="t", keep_invalid=True)
    assert storage.get("ééé").status is Status.INVALID


def test_duplicate_completes_categories_and_keeps_priority(storage: UsernameStorage) -> None:
    storage.add_candidates([NewCandidate("nova", 80, ("Court",))], source="t")
    storage.add_candidates([NewCandidate("nova", None, ("rare", "court"))], source="t")
    candidate = storage.get("nova")
    assert candidate.priority == 80
    assert candidate.categories == ("court", "rare")


def test_new_check_never_erases_history(storage: UsernameStorage) -> None:
    add(storage, "nova")
    original_id = storage.get("nova").id
    storage.apply_result("nova", manual(Status.AVAILABLE), at=10)
    storage.apply_result("nova", ERROR, at=20)
    storage.apply_result("nova", manual(Status.TAKEN), at=30)
    assert storage.get("nova").id == original_id
    assert [(h.old_status, h.new_status) for h in reversed(storage.history("nova"))] == [
        (None, Status.UNKNOWN),
        (Status.UNKNOWN, Status.AVAILABLE),
        (Status.AVAILABLE, Status.ERROR),
        (Status.ERROR, Status.TAKEN),
    ]


def test_error_is_not_taken_and_is_kept(storage: UsernameStorage) -> None:
    add(storage, "nova")
    storage.apply_result("nova", ERROR)
    storage.apply_result("nova", ERROR)
    assert storage.get("nova").consecutive_errors == 2
    assert storage.get("nova").last_error == "boom"
    assert len(storage.errors("nova")) == 2
    stats = storage.stats()
    assert (stats["TAKEN"], stats["ERROR"], stats["AVAILABLE"]) == (0, 1, 0)

    storage.apply_result("nova", manual(Status.TAKEN))
    assert storage.get("nova").consecutive_errors == 0
    assert storage.get("nova").last_error is None
    assert len(storage.errors("nova")) == 2


def test_rate_limit_is_not_counted_as_candidate_failure(storage: UsernameStorage) -> None:
    add(storage, "nova")
    storage.apply_result("nova", CheckResult(Status.RATE_LIMITED, "t", "429"))
    assert storage.get("nova").consecutive_errors == 0
    assert storage.errors()[0].kind == "RATE_LIMITED"


@pytest.mark.parametrize("status", ["AVAILABLE", "TAKEN"])
def test_database_refuses_unconfirmed_fact(
    storage: UsernameStorage, db_path: str, status: str
) -> None:
    add(storage, "nova")
    conn = sqlite3.connect(db_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE candidates SET status = ?", (status,))
    conn.close()


def test_available_excludes_uncertain_and_stale(storage: UsernameStorage) -> None:
    add(storage, "nova", "luna", "mira", "vega")
    storage.apply_result("nova", manual(Status.AVAILABLE), at=1000)
    storage.apply_result("luna", manual(Status.AVAILABLE), at=10)
    storage.apply_result("mira", ERROR, at=1000)
    names = [c.username for c in storage.available(ttl_seconds=100, now=1050)]
    assert names == ["nova"]
    all_names = [
        c.username for c in storage.available(ttl_seconds=100, include_stale=True, now=1050)
    ]
    assert all_names == ["luna", "nova"]


def test_remove_archives_then_add_restores(storage: UsernameStorage) -> None:
    add(storage, "nova")
    storage.apply_result("nova", manual(Status.TAKEN))
    storage.remove("nova")
    with pytest.raises(CandidateNotFound):
        storage.get("nova")
    assert storage.list_candidates() == []
    assert len(storage.history("nova")) == 2

    watched = storage.add_candidates([NewCandidate("nova")], source="liste", restore=False)
    assert watched.restored == [] and storage.list_candidates() == []

    report = storage.add_candidates([NewCandidate("nova")], source="t")
    assert report.restored == ["nova"]
    assert storage.get("nova").status is Status.TAKEN


def test_list_filters(storage: UsernameStorage) -> None:
    storage.add_candidates(
        [NewCandidate("a_b", 10, ("x",)), NewCandidate("acb", 90), NewCandidate("zed")],
        source="t",
    )
    assert [c.username for c in storage.list_candidates()] == ["acb", "zed", "a_b"]
    # « _ » n'est pas un joker.
    assert [c.username for c in storage.list_candidates(search="a_b")] == ["a_b"]
    assert [c.username for c in storage.list_candidates(category="X")] == ["a_b"]
    assert len(storage.list_candidates(limit=1)) == 1
    assert storage.list_candidates(search="' OR 1=1 --") == []


def test_failed_transaction_writes_nothing(storage: UsernameStorage) -> None:
    with pytest.raises(StorageError):
        storage.add_candidates([NewCandidate("nova"), NewCandidate("luna", 999)], source="t")
    assert storage.stats()["total"] == 0
    add(storage, "nova")  # la connexion reste utilisable
    assert storage.stats()["total"] == 1


def test_concurrent_writers_lose_nothing(db_path: str) -> None:
    failures: list[StorageError] = []

    def work(index: int) -> None:
        try:
            with UsernameStorage(db_path) as store:
                for i in range(20):
                    add(store, f"user{index}_{i}", "shared")
                    store.apply_result("shared", ERROR)
        except StorageError as exc:
            failures.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert failures == []
    with UsernameStorage(db_path) as store:
        assert store.stats()["total"] == 121
        assert store.get("shared").consecutive_errors == 120


def test_data_survives_reopen(db_path: str) -> None:
    with UsernameStorage(db_path) as store:
        add(store, "nova")
    with UsernameStorage(db_path) as store:
        assert store.get("nova").username == "nova"


def test_legacy_results_are_imported_as_unknown(db_path: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE username_checks (id INTEGER PRIMARY KEY, username TEXT UNIQUE,"
        " available BOOLEAN, checked_at REAL, error_message TEXT, source TEXT)"
    )
    conn.execute("INSERT INTO username_checks VALUES (1, 'nova', 1, 5.0, NULL, 'api')")
    conn.execute("INSERT INTO username_checks VALUES (2, 'luna', 0, 6.0, '[500]', 'api')")
    conn.commit()
    conn.close()
    with UsernameStorage(db_path) as store:
        assert {c.status for c in store.list_candidates()} == {Status.UNKNOWN}
        assert store.available(ttl_seconds=1e12) == []
        assert store.get("nova").added_at == 5.0
    with UsernameStorage(db_path) as store:
        assert store.stats()["total"] == 2
    conn = sqlite3.connect(db_path)
    assert conn.execute("SELECT COUNT(*) FROM username_checks").fetchone() == (2,)
    conn.close()


def make_version_1(db_path: str) -> None:
    """Base réaliste de la version 1 : même schéma, ancienne contrainte d'origine."""
    with UsernameStorage(db_path) as store:
        store.add_candidates([NewCandidate("nova", 80, ("court",)), NewCandidate("luna")], source="t")
        store.apply_result("nova", manual(Status.TAKEN), at=5)
        store.apply_result("luna", ERROR, at=6)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.execute("PRAGMA writable_schema = ON")
    conn.execute(
        "UPDATE sqlite_master SET sql = replace(sql, ?, ?) WHERE name = 'candidates'",
        ("'provider', 'manual', 'unofficial'", "'provider', 'manual'"),
    )
    conn.execute("PRAGMA user_version = 1")
    conn.close()


def schema_of(db_path: str) -> list[tuple[str, str]]:
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT name, sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY name"
    ).fetchall()
    conn.close()
    return rows


def test_version_1_is_upgraded_without_loss(db_path: str, tmp_path: Path) -> None:
    make_version_1(db_path)
    unofficial = CheckResult(Status.AVAILABLE, "x", confirmed_by=Confirmation.UNOFFICIAL)
    conn = sqlite3.connect(db_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE candidates SET status='AVAILABLE', confirmed_by='unofficial'")
    conn.close()

    with UsernameStorage(db_path) as store:
        nova = store.get("nova")
        assert (nova.status, nova.priority, nova.categories) == (Status.TAKEN, 80, ("court",))
        assert len(store.history("nova")) == 2 and len(store.errors("luna")) == 1
        store.apply_result("nova", unofficial, at=7)
        assert store.get("nova").confirmed_by is Confirmation.UNOFFICIAL
        with pytest.raises(StorageError):  # les clés étrangères restent actives
            store._execute("INSERT INTO categories VALUES (999, 'x')")

    fresh = str(tmp_path / "fresh.db")
    UsernameStorage(fresh).close()
    assert schema_of(db_path) == schema_of(fresh)
    conn = sqlite3.connect(db_path)
    assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_failed_upgrade_leaves_version_1_intact(db_path: str) -> None:
    make_version_1(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("INSERT INTO categories VALUES (999, 'orphelin')")
    conn.commit()
    conn.close()
    before = schema_of(db_path)
    with pytest.raises(StorageError, match="migration annulée"):
        UsernameStorage(db_path)
    assert schema_of(db_path) == before
    conn = sqlite3.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone() == (1,)
    assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone() == (2,)
    conn.close()


def test_unusable_databases(tmp_path: Path) -> None:
    corrupt = tmp_path / "bad.db"
    corrupt.write_bytes(b"not a database" * 100)
    with pytest.raises(StorageError):
        UsernameStorage(str(corrupt))
    with pytest.raises(StorageError):
        UsernameStorage(str(tmp_path / "absent" / "x.db"))

    newer = tmp_path / "newer.db"
    conn = sqlite3.connect(newer)
    conn.execute("PRAGMA user_version = 99")
    conn.close()
    with pytest.raises(StorageError, match="plus récente"):
        UsernameStorage(str(newer))


def test_only_one_run_at_a_time(storage: UsernameStorage) -> None:
    first, resumed = storage.start_run(1000)
    assert not resumed
    with pytest.raises(MonitorAlreadyRunning):
        storage.start_run(1010)
    second, resumed = storage.start_run(1200)  # la première ne répond plus
    assert resumed
    assert not storage.heartbeat(first, 1201)
    assert storage.heartbeat(second, 1201)
    storage.finish_run(second, "COMPLETED", 0, 1202)
    assert storage.start_run(1203)[1] is False


def test_request_slots_are_shared_between_processes(db_path: str) -> None:
    with UsernameStorage(db_path) as one, UsernameStorage(db_path) as two:
        assert one.reserve_request_slot(1000, 2) == 0
        assert two.reserve_request_slot(1000, 2) == 2
        assert one.reserve_request_slot(1000, 2) == 4
        assert two.reserve_request_slot(10, 2) == 2  # horloge reculée


def test_many_processes_keep_their_distance(storage: UsernameStorage) -> None:
    """Plusieurs réservations à l'avance ne passent pas pour une horloge reculée."""
    waits = [storage.reserve_request_slot(1000, 300) for _ in range(10)]
    assert waits == [300 * i for i in range(10)]


def test_pause_is_never_shortened(storage: UsernameStorage) -> None:
    storage.extend_pause(9.5)
    storage.extend_pause(1000.0)
    storage.extend_pause(200.0)
    assert storage.get_meta_float("rate_limited_until") == 1000


@pytest.mark.parametrize("count", [3, 600])
def test_categories_are_read_in_bulk(storage: UsernameStorage, count: int) -> None:
    storage.add_candidates(
        [NewCandidate(f"nom{i}", None, ("b", f"c{i}")) for i in range(count)], source="t"
    )
    found = {c.username: c.categories for c in storage.list_candidates()}
    assert found == {f"nom{i}": ("b", f"c{i}") for i in range(count)}


def test_activity(storage: UsernameStorage) -> None:
    add(storage, "nova", "luna", "mira")
    storage.apply_result("nova", manual(Status.TAKEN), at=100_000)
    storage.apply_result("luna", manual(Status.TAKEN), at=90_000)
    storage.apply_result("mira", CheckResult(Status.RATE_LIMITED, "t", "429"), at=5)
    assert storage.activity(100_010) == {"hour": 1, "day": 2, "limits": 1}


def test_skipped_names_batches_and_matches_single_lookup(storage: UsernameStorage) -> None:
    names = [f"user{i:04d}" for i in range(1100)]
    storage.add_candidates([NewCandidate(name) for name in names], source="test")
    storage.apply_result(names[3], manual(Status.AVAILABLE))
    storage.apply_result(names[777], manual(Status.TAKEN))
    storage.remove(names[999])

    skipped = storage.skipped_names(names, skip_checked=True)
    assert skipped == {names[3], names[777], names[999]}
    assert storage.skipped_names(names, skip_checked=False) == {names[999]}
