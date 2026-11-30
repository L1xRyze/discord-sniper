"""Frontière avec l'API Discord. Ce module n'envoie aucune requête.

Constat vérifié le 2026-11-30 dans les sources officielles :
- https://docs.discord.com/developers/resources/user
- https://github.com/discord/discord-api-spec (specs/openapi.json, v10)

Aucun endpoint documenté n'indique si un pseudo est libre. La seule opération
officielle sur un pseudo, `PATCH /users/@me`, modifie réellement le compte : elle
est proscrite ici. Les routes « pomelo » citées sur le web sont privées ; la seule
que l'utilisateur peut activer est isolée dans `unofficial_check.py`.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from email.utils import parsedate_to_datetime

from models import Status
from verification import AvailabilityProvider

SOURCES = (
    "https://docs.discord.com/developers/resources/user",
    "https://github.com/discord/discord-api-spec",
)


def get_authorized_provider() -> AvailabilityProvider | None:
    """Méthode officielle de vérification, ou None tant qu'il n'en existe pas.

    Si Discord en publie une, l'implémenter (protocole AvailabilityProvider) et
    la renvoyer ici : le reste de l'application l'utilisera sans autre changement.
    """
    return None


def classify_http_status(status_code: int) -> Status:
    """Statut d'une réponse HTTP considérée seule.

    Un code HTTP ne prouve jamais qu'un pseudo est libre ou pris : seul le contenu
    d'une réponse documentée pourrait le faire.
    """
    if status_code == 429:
        return Status.RATE_LIMITED
    if status_code in (401, 403) or status_code >= 500:
        return Status.ERROR
    return Status.UNKNOWN


def parse_retry_after(headers: Mapping[str, str], now: float | None = None) -> float | None:
    """Durée d'attente de l'en-tête `Retry-After` (secondes ou date), si exploitable."""
    raw = next((v for k, v in headers.items() if k.lower() == "retry-after"), None)
    if raw is None:
        return None
    try:
        value = float(raw)
    except ValueError:
        try:
            date = parsedate_to_datetime(raw).timestamp()
        except (ValueError, OverflowError, OSError):
            return None
        value = date - (time.time() if now is None else now)
    return value if math.isfinite(value) and value > 0 else None
