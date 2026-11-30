"""Moteur de surveillance : reprise, arrêt propre, respect des limites."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from errors import ImportFileError
from importers import load_candidates
from models import CheckResult, Status
from verification import CheckService

logger = logging.getLogger(__name__)

HEARTBEAT_SECONDS = 10.0
BATCH_SIZE = 200


@dataclass(slots=True)
class MonitorReport:
    """Bilan d'une surveillance."""

    automatic: bool
    added: int = 0
    checked: int = 0
    resumed_after_interruption: bool = False
    stopped: bool = False
    list_errors: list[str] = field(default_factory=list)
    by_status: dict[Status, int] = field(default_factory=dict)

    def count(self, result: CheckResult) -> None:
        self.checked += 1
        self.by_status[result.status] = self.by_status.get(result.status, 0) + 1


class Monitor:
    """Surveille les candidats de la base et des listes personnalisées.

    La progression est dans la base (`next_check_at`), enregistrée après chaque
    pseudo : une reprise ne refait pas ce qui a déjà été vérifié.
    """

    def __init__(self, service: CheckService, lists: Sequence[Path] = ()) -> None:
        self.service = service
        self.storage = service.storage
        self.lists = tuple(lists)

    async def run(self, *, once: bool = False, force: bool = False) -> MonitorReport:
        report = MonitorReport(automatic=self.service.engine.automatic)
        run_id, report.resumed_after_interruption = self.storage.start_run(
            self.service.clock(), force=force
        )
        state = "FAILED"
        heartbeat = asyncio.create_task(self._heartbeat(run_id))
        try:
            await self._loop(report, once=once)
            report.stopped = self.service.stop.is_set()
            state = "STOPPED" if report.stopped else "COMPLETED"
        except asyncio.CancelledError:
            state = "STOPPED"
            raise
        finally:
            heartbeat.cancel()
            await asyncio.gather(heartbeat, return_exceptions=True)
            self.storage.finish_run(run_id, state, report.checked, self.service.clock())
        return report

    async def _loop(self, report: MonitorReport, *, once: bool) -> None:
        while not self.service.stop.is_set():
            self._sync_lists(report)
            if not report.automatic:
                return
            await self._check_due(report)
            if once or await self.service.pause(self._delay_before_next_cycle()):
                return

    async def _check_due(self, report: MonitorReport) -> None:
        for candidate in self.storage.due(self.service.clock(), BATCH_SIZE):
            if self.service.stop.is_set() or self.service.rate_limit_remaining() > 0:
                return
            result = await self.service.check(candidate.username)
            if result is None:
                return
            report.count(result)
            logger.info("%s : %s %s", candidate.username, result.status, result.detail)

    def _delay_before_next_cycle(self) -> float:
        settings = self.service.settings
        delay = settings.monitor_interval_seconds
        next_due = self.storage.next_due_at()
        if next_due is not None:
            delay = min(delay, next_due - self.service.clock())
        return max(
            delay,
            self.service.rate_limit_remaining(),
            settings.min_request_interval_seconds,
        )

    def _sync_lists(self, report: MonitorReport) -> None:
        for path in self.lists:
            try:
                added = self.storage.add_candidates(
                    load_candidates(path),
                    source=f"liste:{path.name}",
                    at=self.service.clock(),
                    restore=False,
                )
            except ImportFileError as exc:
                logger.warning("%s", exc)
                report.list_errors.append(str(exc))
                continue
            report.added += len(added.added)

    async def _heartbeat(self, run_id: int) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            if not self.storage.heartbeat(run_id, self.service.clock()):
                logger.error("Une autre surveillance a pris le relais : arrêt.")
                self.service.stop.set()
                return
