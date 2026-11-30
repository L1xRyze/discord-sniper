"""Types partagés : statuts, résultats de vérification, candidats."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum


class Status(StrEnum):
    """État connu d'un pseudo."""

    AVAILABLE = "AVAILABLE"
    TAKEN = "TAKEN"
    INVALID = "INVALID"
    UNKNOWN = "UNKNOWN"
    ERROR = "ERROR"
    RATE_LIMITED = "RATE_LIMITED"

    @property
    def needs_confirmation(self) -> bool:
        """Vrai pour les statuts qui affirment un fait côté Discord."""
        return self in (Status.AVAILABLE, Status.TAKEN)

    @property
    def is_failure(self) -> bool:
        return self in (Status.ERROR, Status.RATE_LIMITED)


class Confirmation(StrEnum):
    """Origine d'une confirmation."""

    PROVIDER = "provider"
    MANUAL = "manual"
    UNOFFICIAL = "unofficial"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Résultat d'une vérification.

    AVAILABLE et TAKEN sont impossibles à construire sans `confirmed_by` :
    un résultat incertain ne peut donc pas devenir une disponibilité.
    """

    status: Status
    source: str
    detail: str = ""
    confirmed_by: Confirmation | None = None
    retry_after: float | None = None

    def __post_init__(self) -> None:
        if self.status.needs_confirmation != (self.confirmed_by is not None):
            raise ValueError(
                f"{self.status} et confirmed_by={self.confirmed_by!r} sont incohérents"
            )


@dataclass(frozen=True, slots=True)
class Candidate:
    """Pseudo suivi dans la base."""

    id: int
    username: str
    status: Status
    confirmed_by: Confirmation | None
    priority: int
    added_at: float
    last_checked_at: float | None
    next_check_at: float
    consecutive_errors: int
    last_error: str | None
    categories: tuple[str, ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class HistoryEntry:
    """Changement de statut conservé définitivement."""

    username: str
    old_status: Status | None
    new_status: Status
    source: str
    detail: str
    at: float


@dataclass(frozen=True, slots=True)
class ErrorEntry:
    """Erreur rencontrée pendant une vérification."""

    username: str
    kind: str
    message: str
    at: float
