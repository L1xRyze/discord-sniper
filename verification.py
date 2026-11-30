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

    async def check(self, username: str) -> CheckResult | None:
        """Vérifie un candidat enregistré ; None si un arrêt est demandé avant."""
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
        wait = self.storage.reserve_request_slot(
            self.clock(), self.settings.min_request_interval_seconds
        )
        if await self.pause(wait):
            return None
        # Un autre processus a pu atteindre la limite pendant l'attente.
        remaining = self.rate_limit_remaining()
        if remaining > 0:
            return self._limited(remaining)

        result = await self.engine.check(username)
        self._store(username, result)
        return result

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
            self.storage.set_meta("rate_limited_until", repr(now + delay))
        elif result.retry_after is not None:  # accès refusé
            self.storage.set_meta("rate_limited_until", repr(now + result.retry_after))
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
