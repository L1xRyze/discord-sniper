"""Moteur de vérification.

Le moteur n'a pas de méthode par défaut : Discord n'en documente aucune (voir
`discord_api.py`). Sans méthode autorisée, il ne valide que le format et renvoie
UNKNOWN, sans requête réseau.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Callable
from typing import Protocol

from config import Settings
from errors import ProviderBlocked, ProviderError, ProviderNetworkError, ProviderRateLimited
from models import CheckResult, Confirmation, Status
from storage import UsernameStorage
from validation import normalize, validation_error

logger = logging.getLogger(__name__)

# Origine d'un RATE_LIMITED renvoyé sans envoyer de requête.
LOCAL_LIMIT_SOURCE = "limite en cours"
# Origine d'un UNKNOWN renvoyé sans requête : pseudo tranché pendant l'attente.
LOCAL_SKIP_SOURCE = "déjà traité"
SPEED_UP_AFTER = 30
SPEED_UP_FACTOR = 0.95
NO_PROVIDER_DETAIL ="aucune méthode de vérification officielle n'existe"


class AvailabilityProvider(Protocol):
    """Méthode de vérification en lecture seule.

    `check` ne doit modifier aucun compte, lève une ProviderError en cas d'échec,
    et ne renvoie AVAILABLE ou TAKEN que sur une réponse explicite, avec
    `confirmed_by` égal à `confirmation` : PROVIDER pour une méthode officielle,
    UNOFFICIAL sinon.
    """

    name: str
    documentation_url: str
    confirmation: Confirmation

    async def check(self, username: str) -> CheckResult: ...


class VerificationEngine:
    """Traduit toute issue d'une vérification en un statut sûr."""

    def __init__(self, provider: AvailabilityProvider | None, timeout: float) -> None:
        if provider is not None and not provider.documentation_url.startswith("https://"):
            raise ValueError("une méthode de vérification doit citer sa documentation")
        if provider is not None and provider.confirmation is Confirmation.MANUAL:
            raise ValueError("une méthode ne peut pas se dire manuelle")
        self._provider = provider
        self._timeout = timeout

    @property
    def automatic(self) -> bool:
        """Vrai si une méthode autorisée est disponible."""
        return self._provider is not None

    def check_format(self, username: str) -> CheckResult | None:
        """Résultat INVALID si le format est refusé, sinon None."""
        reason = validation_error(normalize(username))
        return None if reason is None else CheckResult(Status.INVALID, "format", reason)

    async def check(self, username: str) -> CheckResult:
        invalid = self.check_format(username)
        if invalid is not None:
            return invalid
        if self._provider is None:
            return CheckResult(Status.UNKNOWN, "aucune", NO_PROVIDER_DETAIL)

        name = self._provider.name
        try:
            async with asyncio.timeout(self._timeout):
                result = await self._provider.check(normalize(username))
        except ProviderRateLimited as exc:
            return CheckResult(
                Status.RATE_LIMITED, name, str(exc), retry_after=exc.retry_after
            )
        except TimeoutError:
            return CheckResult(Status.ERROR, name, "délai dépassé")
        except (ProviderNetworkError, OSError) as exc:
            return CheckResult(Status.ERROR, name, f"erreur réseau : {exc}")
        except ProviderBlocked as exc:
            return CheckResult(Status.ERROR, name, str(exc), retry_after=exc.retry_after)
        except ProviderError as exc:
            return CheckResult(Status.ERROR, name, str(exc))
        except Exception as exc:  # une méthode défaillante ne doit rien affirmer
            logger.exception("Erreur inattendue de la méthode %s", name)
            return CheckResult(Status.ERROR, name, f"erreur inattendue : {exc!r}")

        if not isinstance(result, CheckResult):
            return CheckResult(Status.ERROR, name, "réponse inexploitable")
        if result.status.needs_confirmation and (
            result.confirmed_by is not self._provider.confirmation
        ):
            return CheckResult(Status.ERROR, name, "confirmation d'origine incorrecte")
        return result


class CheckService:
    """Vérifie des candidats en respectant les limites, et enregistre le résultat.

    L'échéance d'une limite et la date de la dernière requête sont dans la base :
    un redémarrage ne permet donc pas de les ignorer.
    """

    def __init__(
        self,
        storage: UsernameStorage,
        engine: VerificationEngine,
        settings: Settings,
        *,
        clock: Callable[[], float] = time.time,
        stop: asyncio.Event | None = None,
    ) -> None:
        self.storage = storage
        self.engine = engine
        self.settings = settings
        self.clock = clock
        self.stop = stop or asyncio.Event()

    async def pause(self, seconds: float) -> bool:
        """Attend ; renvoie True si un arrêt est demandé."""
        if seconds <= 0:
            return self.stop.is_set()
        try:
            async with asyncio.timeout(seconds):
                await self.stop.wait()
        except TimeoutError:
            return False
        return True

    def rate_limit_remaining(self) -> float:
        return max(0.0, self.storage.get_meta_float("rate_limited_until") - self.clock())

    def interval(self) -> float:
        """Espacement actuel, jamais inférieur au minimum configuré."""
        base = self.settings.min_request_interval_seconds
        if not self.settings.adaptive_delay:
            return base
        slowest = max(base, self.settings.max_request_interval_seconds)
        return min(slowest, max(base, self.storage.get_meta_float("adaptive_interval")))

    def next_request_in(self) -> float:
        """Secondes avant la prochaine requête possible (pause ou créneau réservé)."""
        slot = self.storage.get_meta_float("last_request_at") - self.clock()
        return max(0.0, slot, self.rate_limit_remaining())

    async def check(
        self, username: str, *, skip: Callable[[], bool] | None = None
    ) -> CheckResult | None:
        """Vérifie un candidat enregistré ; None si un arrêt est demandé avant.

        `skip` est consulté juste avant l'envoi : un autre processus a pu traiter le
        pseudo pendant l'attente.
        """
        invalid = self.engine.check_format(username)
        if invalid is not None:
            self._store(username, invalid)
            return invalid
        if not self.engine.automatic:
            # Rien n'a été vérifié : ni statut, ni date ne doivent changer.
            return await self.engine.check(username)

        remaining = self.rate_limit_remaining()
        if remaining > 0:
            return self._limited(remaining)
        wait = self.storage.reserve_request_slot(self.clock(), self.interval())
        if await self.pause(wait):
            return None
        # Un autre processus a pu atteindre la limite pendant l'attente.
        remaining = self.rate_limit_remaining()
        if remaining > 0:
            return self._limited(remaining)

        if skip is not None and skip():
            return CheckResult(Status.UNKNOWN, LOCAL_SKIP_SOURCE)
        result = await self.engine.check(username)
        self._store(username, result)
        if self.settings.adaptive_delay:
            self._adapt(result)
        return result

    def _adapt(self, result: CheckResult) -> None:
        """Ralentit après une limite, accélère lentement après des succès.

        Le ralentissement double l'espacement, sans dépasser le rythme réellement
        accepté : durée du cycle, pause comprise, divisée par les requêtes passées.
        """
        meta, now = self.storage, self.clock()
        accepted = meta.get_meta_float("cycle_count")
        if result.status is Status.RATE_LIMITED:
            current = self.interval()
            slower = current * 2
            if accepted:
                cycle = now - meta.get_meta_float("cycle_start") + self.rate_limit_remaining()
                slower = min(slower, max(current, cycle / accepted))
            meta.set_meta("adaptive_interval", repr(slower))  # plafonné par interval()
            meta.set_meta("cycle_count", "0")
        elif not result.status.is_failure:
            if not accepted:
                meta.set_meta("cycle_start", repr(now))
            accepted += 1
            meta.set_meta("cycle_count", repr(accepted))
            if accepted % SPEED_UP_AFTER == 0:
                meta.set_meta("adaptive_interval", repr(self.interval() * SPEED_UP_FACTOR))

    @staticmethod
    def _limited(remaining: float) -> CheckResult:
        return CheckResult(
            Status.RATE_LIMITED,
            LOCAL_LIMIT_SOURCE,
            f"nouvelle requête possible dans {math.ceil(remaining)} s",
            retry_after=remaining,
        )

    def _store(self, username: str, result: CheckResult) -> None:
        now = self.clock()
        delay = self._next_delay(username, result)
        if result.status is Status.RATE_LIMITED:
            self.storage.extend_pause(now + delay)
        elif result.retry_after is not None:  # accès refusé
            self.storage.extend_pause(now + result.retry_after)
        self.storage.apply_result(username, result, at=now, next_check_at=now + delay)

    def _next_delay(self, username: str, result: CheckResult) -> float:
        settings = self.settings
        if result.status is Status.RATE_LIMITED:
            wait = result.retry_after
            if wait is None or not math.isfinite(wait) or wait <= 0:
                return settings.default_retry_after_seconds
            return wait
        if result.status is Status.ERROR:
            failures = self.storage.get(username).consecutive_errors
            backoff = settings.error_backoff_base_seconds * 2.0 ** min(failures, 30)
            return min(backoff, settings.error_backoff_max_seconds)
        return settings.monitor_interval_seconds
