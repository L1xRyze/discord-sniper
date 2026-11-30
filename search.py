"""Recherche automatique : génère des pseudos, les vérifie un par un, les enregistre.

Aucune requête n'est faite ici : la cadence, les pauses et l'enregistrement sont
ceux de CheckService. Une limite est attendue ; un refus de Discord arrête tout.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from importers import NewCandidate
from models import CheckResult, Status
from username_generator import NameFormat, UsernameGenerator
from verification import LOCAL_LIMIT_SOURCE, LOCAL_SKIP_SOURCE, CheckService

CATEGORY = "recherche"
SOURCE = "recherche automatique"
MAX_CONSECUTIVE_FAILURES = 5


@dataclass(frozen=True, slots=True)
class SearchOptions:
    """Réglages d'une recherche ; une limite à 0 est désactivée."""

    formats: tuple[NameFormat, ...]
    max_generated: int
    max_checks: int
    skip_checked: bool = True
    ignored: frozenset[str] = frozenset()
    categories: tuple[str, ...] = ()


@dataclass(slots=True)
class SearchReport:
    """Compteurs de la session."""

    generated: int = 0
    skipped: int = 0
    requests: int = 0
    limited: int = 0
    by_status: dict[Status, int] = field(default_factory=dict)
    found: list[str] = field(default_factory=list)
    end_reason: str = "tous les formats sont épuisés"
    failed: bool = False
    generation_seconds: float = 0.0
    started_at: float = 0.0
    ended_at: float = 0.0

    @property
    def checked(self) -> int:
        return sum(self.by_status.values())

    def count(self, status: Status) -> int:
        return self.by_status.get(status, 0)

    @property
    def generated_per_second(self) -> float:
        """Vitesse du générateur seul, hors attente des vérifications."""
        return self.generated / max(self.generation_seconds, 1e-9)

    @property
    def checked_per_hour(self) -> float:
        elapsed = self.ended_at - self.started_at
        return self.checked * 3600 / elapsed if elapsed > 0 else 0.0


class Search:
    """Enchaîne génération et vérification jusqu'à une limite ou un arrêt."""

    def __init__(
        self,
        service: CheckService,
        generator: UsernameGenerator,
        options: SearchOptions,
        *,
        on_result: Callable[[str, CheckResult, SearchReport], None],
        on_wait: Callable[[float], None],
    ) -> None:
        self.service = service
        self.storage = service.storage
        self.generator = generator
        self.options = options
        self.report = SearchReport()
        self._on_result = on_result
        self._on_wait = on_wait
        self._failures = 0

    async def run(self) -> SearchReport:
        report, options = self.report, self.options
        report.started_at = self.service.clock()
        names = self._names()
        while True:
            await asyncio.sleep(0)  # laisse passer une demande d'arrêt
            if self.service.stop.is_set() or self._limit_reached():
                break
            before = time.perf_counter()
            name = next(names, None)
            report.generation_seconds += time.perf_counter() - before
            if name is None:
                break
            report.generated += 1
            if name in options.ignored or self._decided(name):
                report.skipped += 1
                continue
            self.storage.add_candidates(
                [NewCandidate(name, None, (CATEGORY, *options.categories))],
                source=SOURCE,
                at=self.service.clock(),
                restore=False,
            )
            result = await self._check(name)
            if result is None:
                break
            if result.source == LOCAL_SKIP_SOURCE:
                report.skipped += 1
                continue
            report.by_status[result.status] = report.count(result.status) + 1
            if result.status is Status.AVAILABLE:
                report.found.append(name)
            self._on_result(name, result, report)
            if self._must_give_up(result):
                break
        if self.service.stop.is_set():
            report.end_reason = "arrêt demandé"
        report.ended_at = self.service.clock()
        return report

    def _decided(self, name: str) -> bool:
        return self.storage.should_skip(name, skip_checked=self.options.skip_checked)

    def _names(self) -> Iterator[str]:
        """D'abord les pseudos restés en attente, puis les nouveaux, sans doublon."""
        formats = self.options.formats
        waiting = self.storage.pending(CATEGORY, self.service.clock())
        queue = dict.fromkeys(n for n in waiting if any(f.accepts(n) for f in formats))
        yield from queue
        for name in self.generator.generate_formats(formats):
            if name not in queue:
                yield name

    def _limit_reached(self) -> bool:
        options = self.options
        if options.max_checks and self.report.requests >= options.max_checks:
            self.report.end_reason = "nombre maximal de vérifications atteint"
            return True
        if options.max_generated and self.report.generated >= options.max_generated:
            self.report.end_reason = "nombre maximal de générations atteint"
            return True
        return False

    async def _check(self, name: str) -> CheckResult | None:
        """Vérifie un pseudo en attendant la fin des limites ; None pour arrêter."""
        while True:
            remaining = self.service.rate_limit_remaining()
            if remaining > 0:
                self._on_wait(remaining)
                if await self.service.pause(remaining):
                    return None
                continue
            result = await self.service.check(name, skip=lambda: self._decided(name))
            if result is None:
                return None
            if result.source == LOCAL_SKIP_SOURCE:
                return result
            if result.status is not Status.RATE_LIMITED:
                self.report.requests += 1
                return result
            if result.source == LOCAL_LIMIT_SOURCE:  # posée par un autre processus
                continue
            self.report.requests += 1
            self.report.limited += 1
            if self._must_give_up(result):
                return None
            if self.options.max_checks and self.report.requests >= self.options.max_checks:
                self._limit_reached()
                return None

    def _must_give_up(self, result: CheckResult) -> bool:
        """Vrai si Discord refuse l'accès ou si les échecs s'enchaînent."""
        if not result.status.is_failure:
            self._failures = 0
            return False
        self._failures += 1
        blocked = result.status is Status.ERROR and result.retry_after is not None
        if not blocked and self._failures < MAX_CONSECUTIVE_FAILURES:
            return False
        self.report.failed = True
        self.report.end_reason = (
            f"refus de Discord : {result.detail}"
            if blocked
            else f"{self._failures} échecs de suite ({result.detail})"
        )
        return True
