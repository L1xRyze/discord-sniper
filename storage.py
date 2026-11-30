"""Stockage SQLite : candidats, historique, erreurs, surveillances.

L'historique n'est jamais effacé : une vérification ajoute une ligne, et retirer
un candidat l'archive. Les dates sont en secondes epoch (UTC).
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from errors import CandidateNotFound, MonitorAlreadyRunning, StorageError
from importers import NewCandidate
from models import (
    Candidate,
    CheckResult,
    Confirmation,
    ErrorEntry,
    HistoryEntry,
    Status,
)
from validation import normalize, validation_error

SCHEMA_VERSION = 2
BUSY_TIMEOUT_SECONDS = 10.0
RUN_STALE_SECONDS = 90.0
DEFAULT_PRIORITY = 50

_STATUSES = ", ".join(f"'{s.value}'" for s in Status)
_ORIGINS = ", ".join(f"'{c.value}'" for c in Confirmation)
_CANDIDATES = (
    f"""CREATE TABLE candidates (
        id INTEGER PRIMARY KEY,
        username TEXT NOT NULL UNIQUE,
        status TEXT NOT NULL DEFAULT 'UNKNOWN' CHECK (status IN ({_STATUSES})),
        confirmed_by TEXT CHECK (confirmed_by IN ({_ORIGINS})),
        priority INTEGER NOT NULL DEFAULT {DEFAULT_PRIORITY}
            CHECK (priority BETWEEN 0 AND 100),
        source TEXT NOT NULL,
        added_at REAL NOT NULL,
        last_checked_at REAL,
        next_check_at REAL NOT NULL DEFAULT 0,
        consecutive_errors INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        archived_at REAL,
        CHECK ((status IN ('AVAILABLE', 'TAKEN')) = (confirmed_by IS NOT NULL))
    )""",
    "CREATE INDEX idx_candidates_due ON candidates(archived_at, next_check_at)",
    "CREATE INDEX idx_candidates_status ON candidates(status)",
)
_SCHEMA = (
    *_CANDIDATES,
    """CREATE TABLE categories (
        candidate_id INTEGER NOT NULL REFERENCES candidates(id),
        name TEXT NOT NULL,
        PRIMARY KEY (candidate_id, name)
    )""",
    """CREATE TABLE status_history (
        id INTEGER PRIMARY KEY,
        candidate_id INTEGER NOT NULL REFERENCES candidates(id),
        old_status TEXT,
        new_status TEXT NOT NULL,
        source TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        at REAL NOT NULL
    )""",
    "CREATE INDEX idx_history ON status_history(candidate_id, id)",
    """CREATE TABLE errors (
        id INTEGER PRIMARY KEY,
        candidate_id INTEGER NOT NULL REFERENCES candidates(id),
        kind TEXT NOT NULL,
        message TEXT NOT NULL,
        at REAL NOT NULL
    )""",
    "CREATE INDEX idx_errors ON errors(candidate_id, id)",
    """CREATE TABLE runs (
        id INTEGER PRIMARY KEY,
        state TEXT NOT NULL,
        started_at REAL NOT NULL,
        heartbeat_at REAL NOT NULL,
        ended_at REAL,
        checked INTEGER NOT NULL DEFAULT 0
    )""",
    "CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
)


@dataclass(slots=True)
class AddReport:
    """Bilan d'un ajout."""

    added: list[str] = field(default_factory=list)
    restored: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    invalid: dict[str, str] = field(default_factory=dict)


class UsernameStorage:
    """Accès à la base. Une instance par thread ou processus."""

    def __init__(self, db_path: str = "sniper_results.db") -> None:
        self.db_path = db_path
        if db_path != ":memory:" and not Path(db_path).resolve().parent.is_dir():
            raise StorageError(f"dossier inexistant pour la base : {db_path}")
        try:
            self._conn = sqlite3.connect(
                db_path, timeout=BUSY_TIMEOUT_SECONDS, isolation_level=None
            )
        except sqlite3.Error as exc:
            raise StorageError(f"ouverture impossible de {db_path} : {exc}") from exc
        self._conn.row_factory = sqlite3.Row
        try:
            # La migration recrée une table référencée : les clés étrangères sont
            # contrôlées à la fin de sa transaction, puis activées.
            self._execute("PRAGMA foreign_keys = OFF")
            self._execute("PRAGMA legacy_alter_table = ON")
            self._enable_wal()
            self._migrate()
            self._execute("PRAGMA legacy_alter_table = OFF")
            self._execute("PRAGMA foreign_keys = ON")
        except BaseException:
            self._conn.close()
            raise

    def __enter__(self) -> Self:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._conn.close()

    # --- Accès bas niveau -------------------------------------------------

    def _execute(self, sql: str, params: Iterable[object] = ()) -> sqlite3.Cursor:
        try:
            return self._conn.execute(sql, tuple(params))
        except sqlite3.Error as exc:
            raise StorageError(f"base {self.db_path} : {exc}") from exc

    def _all(self, sql: str, params: Iterable[object] = ()) -> list[sqlite3.Row]:
        try:
            return self._conn.execute(sql, tuple(params)).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"base {self.db_path} : {exc}") from exc

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """Transaction d'écriture : tout est enregistré, ou rien."""
        self._execute("BEGIN IMMEDIATE")
        try:
            yield
            self._execute("COMMIT")
        except BaseException:
            if self._conn.in_transaction:
                self._execute("ROLLBACK")
            raise

    def _enable_wal(self) -> None:
        # Le passage en WAL ignore le délai d'attente de SQLite : on réessaie.
        deadline = time.monotonic() + BUSY_TIMEOUT_SECONDS
        while True:
            try:
                self._conn.execute("PRAGMA journal_mode = WAL").fetchone()
                return
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc) or time.monotonic() > deadline:
                    raise StorageError(f"base {self.db_path} : {exc}") from exc
                time.sleep(0.05)
            except sqlite3.DatabaseError as exc:
                raise StorageError(f"base {self.db_path} illisible : {exc}") from exc

    def _migrate(self) -> None:
        with self._transaction():
            version = self._execute("PRAGMA user_version").fetchone()[0]
            if version > SCHEMA_VERSION:
                raise StorageError(
                    f"base {self.db_path} créée par une version plus récente ({version})"
                )
            if version == SCHEMA_VERSION:
                return
            if version == 0:
                for statement in _SCHEMA:
                    self._execute(statement)
                self._import_legacy()
            else:
                self._upgrade_candidates()
            self._execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    def _upgrade_candidates(self) -> None:
        """Version 1 vers 2 : la contrainte admet l'origine « unofficial »."""
        self._execute("ALTER TABLE candidates RENAME TO candidates_v1")
        self._execute("DROP INDEX idx_candidates_due")
        self._execute("DROP INDEX idx_candidates_status")
        for statement in _CANDIDATES:
            self._execute(statement)
        columns = ", ".join(r["name"] for r in self._all("PRAGMA table_info(candidates)"))
        self._execute(
            f"INSERT INTO candidates ({columns}) SELECT {columns} FROM candidates_v1"
        )
        self._execute("DROP TABLE candidates_v1")
        if self._all("PRAGMA foreign_key_check"):
            raise StorageError(f"base {self.db_path} : migration annulée, liens incohérents")

    def _import_legacy(self) -> None:
        """Reprend les pseudos de l'ancienne version, remis à UNKNOWN.

        Ses résultats ne sont pas fiables : toute erreur y valait « pris ». La
        table d'origine est laissée intacte.
        """
        exists = self._execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'username_checks'"
        ).fetchone()
        if not exists:
            return
        for row in self._all("SELECT username, checked_at FROM username_checks"):
            self._insert(
                NewCandidate(str(row["username"])),
                source="ancienne version",
                at=float(row["checked_at"]),
                detail="ancien résultat non fiable, ignoré",
                report=AddReport(),
                keep_invalid=True,
                restore=False,
            )

    # --- Candidats --------------------------------------------------------

    def add_candidates(
        self,
        candidates: Iterable[NewCandidate],
        *,
        source: str,
        at: float | None = None,
        keep_invalid: bool = False,
        restore: bool = True,
    ) -> AddReport:
        """Ajoute des candidats en une transaction.

        Un doublon garde son statut ; ses catégories sont complétées. Un candidat
        archivé est rétabli, sauf si `restore` est faux.
        """
        report = AddReport()
        now = time.time() if at is None else at
        with self._transaction():
            for candidate in candidates:
                self._insert(
                    candidate,
                    source=source,
                    at=now,
                    detail="ajout",
                    report=report,
                    keep_invalid=keep_invalid,
                    restore=restore,
                )
        return report

    def _insert(
        self,
        new: NewCandidate,
        *,
        source: str,
        at: float,
        detail: str,
        report: AddReport,
        keep_invalid: bool,
        restore: bool,
    ) -> None:
        username = normalize(new.username)
        reason = validation_error(username)
        if reason is not None:
            report.invalid[username] = reason
            if not keep_invalid or not username:
                return
        row = self._execute(
            "SELECT id, archived_at FROM candidates WHERE username = ?", (username,)
        ).fetchone()
        if row is None:
            status = Status.UNKNOWN if reason is None else Status.INVALID
            candidate_id = self._execute(
                "INSERT INTO candidates (username, status, priority, source, added_at)"
                " VALUES (?, ?, ?, ?, ?)",
                (
                    username,
                    status.value,
                    DEFAULT_PRIORITY if new.priority is None else new.priority,
                    source,
                    at,
                ),
            ).lastrowid
            assert candidate_id is not None
            self._add_history(candidate_id, None, status, source, reason or detail, at)
            report.added.append(username)
        else:
            candidate_id = row["id"]
            if row["archived_at"] is not None:
                if not restore:
                    report.duplicates.append(username)
                    return
                self._execute(
                    "UPDATE candidates SET archived_at = NULL WHERE id = ?", (candidate_id,)
                )
                report.restored.append(username)
            else:
                report.duplicates.append(username)
            if new.priority is not None:
                self._execute(
                    "UPDATE candidates SET priority = ? WHERE id = ?",
                    (new.priority, candidate_id),
                )
        for category in new.categories:
            self._execute(
                "INSERT OR IGNORE INTO categories (candidate_id, name) VALUES (?, ?)",
                (candidate_id, category.strip().lower()),
            )

    def remove(self, username: str, at: float | None = None) -> None:
        """Archive un candidat ; son historique reste consultable."""
        with self._transaction():
            candidate = self.get(username)
            self._execute(
                "UPDATE candidates SET archived_at = ? WHERE id = ?",
                (time.time() if at is None else at, candidate.id),
            )

    def get(self, username: str) -> Candidate:
        """Candidat actif, ou CandidateNotFound."""
        rows = self._all(
            "SELECT * FROM candidates WHERE username = ? AND archived_at IS NULL",
            (normalize(username),),
        )
        if not rows:
            raise CandidateNotFound(f"pseudo absent de la base : {username}")
        return self._candidates(rows)[0]

    def list_candidates(
        self,
        *,
        status: Status | None = None,
        category: str | None = None,
        search: str | None = None,
        limit: int | None = None,
    ) -> list[Candidate]:
        """Candidats actifs, par priorité décroissante."""
        where = ["archived_at IS NULL"]
        params: list[object] = []
        if status is not None:
            where.append("status = ?")
            params.append(status.value)
        if category:
            where.append("id IN (SELECT candidate_id FROM categories WHERE name = ?)")
            params.append(category.strip().lower())
        if search:
            where.append("instr(username, ?) > 0")
            params.append(normalize(search))
        params.append(-1 if limit is None else limit)
        return self._candidates(
            self._all(
                f"SELECT * FROM candidates WHERE {' AND '.join(where)}"
                " ORDER BY priority DESC, length(username), username LIMIT ?",
                params,
            )
        )

    def available(
        self, *, ttl_seconds: float, include_stale: bool = False, now: float | None = None
    ) -> list[Candidate]:
        """Disponibilités confirmées, et par défaut encore récentes."""
        since = (time.time() if now is None else now) - ttl_seconds
        return [
            c
            for c in self.list_candidates(status=Status.AVAILABLE)
            if include_stale or (c.last_checked_at is not None and c.last_checked_at >= since)
        ]

    def should_skip(self, username: str, *, skip_checked: bool) -> bool:
        """Vrai pour un pseudo retiré, ou déjà tranché si `skip_checked`."""
        row = self._execute(
            "SELECT status, archived_at FROM candidates WHERE username = ?",
            (normalize(username),),
        ).fetchone()
        if row is None:
            return False
        known = (Status.AVAILABLE, Status.TAKEN, Status.INVALID)
        return row["archived_at"] is not None or (skip_checked and row["status"] in known)

    def skipped_names(self, usernames: Sequence[str], *, skip_checked: bool) -> set[str]:
        """Retourne en une requête les noms d'un lot à ignorer."""
        names = tuple(dict.fromkeys(normalize(name) for name in usernames if name))
        if not names:
            return set()
        skipped: set[str] = set()
        # 500 paramètres reste compatible avec les limites SQLite anciennes.
        for start in range(0, len(names), 500):
            batch = names[start : start + 500]
            placeholders = ",".join("?" for _ in batch)
            condition = "archived_at IS NOT NULL"
            if skip_checked:
                condition += " OR status IN ('AVAILABLE', 'TAKEN', 'INVALID')"
            rows = self._all(
                f"SELECT username FROM candidates WHERE username IN ({placeholders}) AND ({condition})",
                batch,
            )
            skipped.update(str(row["username"]) for row in rows)
        return skipped

    def pending(self, category: str, now: float) -> list[str]:
        """File d'attente : jamais vérifiés, limités, ou à réessayer ; par priorité."""
        rows = self._all(
            "SELECT username FROM candidates WHERE archived_at IS NULL"
            " AND id IN (SELECT candidate_id FROM categories WHERE name = ?)"
            " AND (status = 'RATE_LIMITED'"
            " OR (status IN ('UNKNOWN', 'ERROR') AND next_check_at <= ?))"
            " ORDER BY priority DESC, id",
            (category, now),
        )
        return [row["username"] for row in rows]

    def due(self, now: float, limit: int) -> list[Candidate]:
        """Candidats à vérifier, les plus prioritaires d'abord."""
        return self._candidates(
            self._all(
                "SELECT * FROM candidates WHERE archived_at IS NULL AND status != 'INVALID'"
                " AND next_check_at <= ? ORDER BY priority DESC, next_check_at, id LIMIT ?",
                (now, limit),
            )
        )

    def next_due_at(self) -> float | None:
        row = self._execute(
            "SELECT MIN(next_check_at) FROM candidates"
            " WHERE archived_at IS NULL AND status != 'INVALID'"
        ).fetchone()
        return None if row[0] is None else float(row[0])

    def _candidates(self, rows: Sequence[sqlite3.Row]) -> list[Candidate]:
        categories: dict[int, list[str]] = {}
        query, params = "SELECT candidate_id, name FROM categories", []
        if len(rows) <= 500:  # au-delà, lire toute la table est plus rapide
            query += f" WHERE candidate_id IN ({', '.join('?' * len(rows))})"
            params = [row["id"] for row in rows]
        for entry in self._all(query + " ORDER BY name", params):
            categories.setdefault(entry["candidate_id"], []).append(entry["name"])
        return [
            Candidate(
                id=row["id"],
                username=row["username"],
                status=Status(row["status"]),
                confirmed_by=Confirmation(row["confirmed_by"]) if row["confirmed_by"] else None,
                priority=row["priority"],
                added_at=row["added_at"],
                last_checked_at=row["last_checked_at"],
                next_check_at=row["next_check_at"],
                consecutive_errors=row["consecutive_errors"],
                last_error=row["last_error"],
                categories=tuple(categories.get(row["id"], ())),
            )
            for row in rows
        ]

    # --- Résultats et historique ------------------------------------------

    def apply_result(
        self,
        username: str,
        result: CheckResult,
        *,
        at: float | None = None,
        next_check_at: float = 0.0,
    ) -> None:
        """Enregistre un résultat. L'historique est complété, jamais remplacé."""
        now = time.time() if at is None else at
        with self._transaction():
            candidate = self.get(username)
            failed = result.status.is_failure
            self._execute(
                "UPDATE candidates SET status = ?, confirmed_by = ?, last_checked_at = ?,"
                " next_check_at = ?, consecutive_errors = ?, last_error = ? WHERE id = ?",
                (
                    result.status.value,
                    result.confirmed_by.value if result.confirmed_by else None,
                    now,
                    next_check_at,
                    # Une limite de requêtes n'est pas une panne du candidat.
                    candidate.consecutive_errors + (result.status is Status.ERROR)
                    if failed
                    else 0,
                    result.detail if failed else None,
                    candidate.id,
                ),
            )
            if failed:
                self._execute(
                    "INSERT INTO errors (candidate_id, kind, message, at) VALUES (?, ?, ?, ?)",
                    (candidate.id, result.status.value, result.detail, now),
                )
            if (
                result.status is not candidate.status
                or result.confirmed_by is not candidate.confirmed_by
                or result.confirmed_by is Confirmation.MANUAL
            ):
                self._add_history(
                    candidate.id,
                    candidate.status,
                    result.status,
                    result.source,
                    result.detail,
                    now,
                )

    def _add_history(
        self,
        candidate_id: int,
        old: Status | None,
        new: Status,
        source: str,
        detail: str,
        at: float,
    ) -> None:
        self._execute(
            "INSERT INTO status_history"
            " (candidate_id, old_status, new_status, source, detail, at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (candidate_id, old.value if old else None, new.value, source, detail, at),
        )

    def history(self, username: str | None = None, limit: int = 50) -> list[HistoryEntry]:
        """Changements de statut, les plus récents d'abord (archivés compris)."""
        rows = self._all(
            "SELECT c.username, h.* FROM status_history h JOIN candidates c"
            " ON c.id = h.candidate_id WHERE ? IS NULL OR c.username = ?"
            " ORDER BY h.id DESC LIMIT ?",
            (*self._name_filter(username), limit),
        )
        return [
            HistoryEntry(
                username=r["username"],
                old_status=Status(r["old_status"]) if r["old_status"] else None,
                new_status=Status(r["new_status"]),
                source=r["source"],
                detail=r["detail"],
                at=r["at"],
            )
            for r in rows
        ]

    def errors(self, username: str | None = None, limit: int = 50) -> list[ErrorEntry]:
        """Erreurs rencontrées, les plus récentes d'abord."""
        rows = self._all(
            "SELECT c.username, e.* FROM errors e JOIN candidates c"
            " ON c.id = e.candidate_id WHERE ? IS NULL OR c.username = ?"
            " ORDER BY e.id DESC LIMIT ?",
            (*self._name_filter(username), limit),
        )
        return [ErrorEntry(r["username"], r["kind"], r["message"], r["at"]) for r in rows]

    @staticmethod
    def _name_filter(username: str | None) -> tuple[str | None, str | None]:
        name = None if username is None else normalize(username)
        return name, name

    def stats(self) -> dict[str, int]:
        """Totaux, dont un par statut."""

        def count(sql: str) -> int:
            return int(self._execute(sql).fetchone()[0])

        result = {
            "total": count("SELECT COUNT(*) FROM candidates WHERE archived_at IS NULL"),
            "archived": count("SELECT COUNT(*) FROM candidates WHERE archived_at IS NOT NULL"),
            "history": count("SELECT COUNT(*) FROM status_history"),
            "errors": count("SELECT COUNT(*) FROM errors"),
            "runs": count("SELECT COUNT(*) FROM runs"),
        }
        counts = {
            row["status"]: row["n"]
            for row in self._all(
                "SELECT status, COUNT(*) AS n FROM candidates"
                " WHERE archived_at IS NULL GROUP BY status"
            )
        }
        return result | {s.value: counts.get(s.value, 0) for s in Status}

    # --- Surveillance -----------------------------------------------------

    def start_run(self, now: float, *, force: bool = False) -> tuple[int, bool]:
        """Ouvre une surveillance : (identifiant, la précédente a été interrompue)."""
        with self._transaction():
            running = self._all("SELECT heartbeat_at FROM runs WHERE state = 'RUNNING'")
            if not force and any(
                abs(now - r["heartbeat_at"]) < RUN_STALE_SECONDS for r in running
            ):
                raise MonitorAlreadyRunning(
                    "une surveillance utilise déjà cette base (après un arrêt brutal,"
                    f" attendre {RUN_STALE_SECONDS:.0f} s ou utiliser --force)"
                )
            self._execute(
                "UPDATE runs SET state = 'INTERRUPTED', ended_at = heartbeat_at"
                " WHERE state = 'RUNNING'"
            )
            run_id = self._execute(
                "INSERT INTO runs (state, started_at, heartbeat_at) VALUES ('RUNNING', ?, ?)",
                (now, now),
            ).lastrowid
        assert run_id is not None
        return run_id, bool(running)

    def heartbeat(self, run_id: int, now: float) -> bool:
        """Signale que la surveillance est active ; faux si elle a été remplacée."""
        cursor = self._execute(
            "UPDATE runs SET heartbeat_at = ? WHERE id = ? AND state = 'RUNNING'",
            (now, run_id),
        )
        return cursor.rowcount == 1

    def finish_run(self, run_id: int, state: str, checked: int, now: float) -> None:
        self._execute(
            "UPDATE runs SET state = ?, checked = ?, ended_at = ?"
            " WHERE id = ? AND state = 'RUNNING'",
            (state, checked, now, run_id),
        )

    def reserve_request_slot(self, now: float, interval: float) -> float:
        """Réserve le prochain créneau de requête ; renvoie l'attente en secondes.

        La réservation est atomique : plusieurs processus sur la même base se
        partagent la cadence au lieu de la multiplier.
        """
        with self._transaction():
            last = self.get_meta_float("last_request_at")
            if last > now + 20 * interval + 60:  # horloge reculée, pas une file de processus
                last = now
            slot = max(now, last + interval)
            self.set_meta("last_request_at", repr(slot))
        return slot - now

    def get_meta_float(self, key: str) -> float:
        row = self._execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return float(row["value"]) if row else 0.0

    def extend_pause(self, until: float) -> None:
        """Repousse la fin de la pause ; ne la raccourcit jamais."""
        self._execute(
            "INSERT INTO meta (key, value) VALUES ('rate_limited_until', ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value"
            " WHERE CAST(excluded.value AS REAL) > CAST(value AS REAL)",
            (repr(until),),
        )

    def activity(self, now: float) -> dict[str, int]:
        """Vérifications récentes et limites rencontrées."""

        def count(sql: str, *params: object) -> int:
            return int(self._execute(sql, params).fetchone()[0])

        checked = "SELECT COUNT(*) FROM candidates WHERE last_checked_at > ?"
        return {
            "hour": count(checked, now - 3600),
            "day": count(checked, now - 86400),
            "limits": count("SELECT COUNT(*) FROM errors WHERE kind = 'RATE_LIMITED'"),
        }

    def set_meta(self, key: str, value: str) -> None:
        self._execute(
            "INSERT INTO meta (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
