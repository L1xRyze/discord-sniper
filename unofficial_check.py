"""Vérification NON OFFICIELLE d'un pseudo, désactivée par défaut.

Seul module du projet autorisé à utiliser le réseau. Il interroge la route dont se
sert la page d'inscription de Discord. Discord ne la documente pas : elle peut
changer ou disparaître, et « non pris » ne garantit pas que le pseudo soit accordé.

Aucun compte, token, cookie ni proxy ; aucune redirection suivie ; aucune imitation
de navigateur ; un refus ou une limite est respecté, jamais contourné.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import math
import ssl
from collections.abc import Mapping
from functools import lru_cache

from discord_api import parse_retry_after
from errors import ProviderBlocked, ProviderError, ProviderNetworkError, ProviderRateLimited
from models import CheckResult, Confirmation, Status

HOST = "discord.com"
PATH = "/api/v9/unique-username/username-attempt-unauthed"
HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "username-availability-check/1.0",
}
SOURCE = "non officielle"
# Description communautaire : Discord n'en publie pas.
DOCUMENTATION_URL = "https://github.com/discord-userdoccers/discord-userdoccers"
MIN_INTERVAL_SECONDS = 30.0
BLOCKED_PAUSE_SECONDS = 3600.0
MAX_BODY_BYTES = 65_536
# Seuls ces motifs, observés ou publiés, prouvent un format refusé.
INVALID_CODES = frozenset(
    {"BASE_TYPE_BAD_LENGTH", "USERNAME_INVALID_CHARACTERS", "USERNAME_INVALID_REPEATING_DOTS"}
)


def interpret(status: int, headers: Mapping[str, str], body: bytes) -> CheckResult:
    """Traduit une réponse. Tout ce qui n'est pas explicite reste UNKNOWN ou une erreur."""
    data = _json_object(body)
    if status == 429:
        raise ProviderRateLimited(_retry_after(headers, data))
    if status in (401, 403):
        raise ProviderBlocked(f"accès refusé par Discord ({status})", BLOCKED_PAUSE_SECONDS)
    if status == 404:
        raise ProviderBlocked("la route n'existe plus (404)", BLOCKED_PAUSE_SECONDS)
    if status == 200:
        taken = data.get("taken")
        if taken is True:
            return CheckResult(Status.TAKEN, SOURCE, "pris", Confirmation.UNOFFICIAL)
        if taken is False:
            return CheckResult(
                Status.AVAILABLE,
                SOURCE,
                "non pris à cet instant, sans garantie",
                Confirmation.UNOFFICIAL,
            )
        return CheckResult(Status.UNKNOWN, SOURCE, "réponse non concluante")
    if status == 400:
        codes = _error_codes(data)
        if codes and codes <= INVALID_CODES:
            return CheckResult(Status.INVALID, SOURCE, ", ".join(sorted(codes)))
        return CheckResult(Status.UNKNOWN, SOURCE, "refus non reconnu (400)")
    raise ProviderError(f"réponse HTTP inattendue ({status})")


def _json_object(body: bytes) -> dict[str, object]:
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return {}
    return data if isinstance(data, dict) else {}


def _error_codes(data: Mapping[str, object]) -> frozenset[str]:
    """Codes d'erreur visant le champ `username`, ou vide si autre chose est refusé."""
    errors = data.get("errors")
    if not isinstance(errors, dict) or set(errors) != {"username"}:
        return frozenset()
    field = errors["username"]
    entries = field.get("_errors") if isinstance(field, dict) else None
    if not isinstance(entries, list):
        return frozenset()
    return frozenset(
        str(entry.get("code")) if isinstance(entry, dict) else "" for entry in entries
    )


def _retry_after(headers: Mapping[str, str], data: Mapping[str, object]) -> float | None:
    """La plus longue des attentes annoncées par l'en-tête et par le corps."""
    waits = [parse_retry_after(headers)]
    raw = data.get("retry_after")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        waits.append(float(raw) if math.isfinite(raw) and raw > 0 else None)
    return max((w for w in waits if w is not None), default=None)


@lru_cache(maxsize=1)
def _tls_context() -> ssl.SSLContext:
    """Contexte TLS partagé : recharger les certificats coûte environ 20 ms."""
    return ssl.create_default_context()


def _post(username: str, timeout: float) -> tuple[int, dict[str, str], bytes]:
    """Une requête, sans nouvelle tentative.

    Pas de connexion persistante : à une requête toutes les 30 s elle n'apporte aucun
    débit, et une connexion périmée obligerait à renvoyer la requête.
    """
    connection = http.client.HTTPSConnection(HOST, timeout=timeout, context=_tls_context())
    try:
        connection.request("POST", PATH, json.dumps({"username": username}), HEADERS)
        response = connection.getresponse()
        return response.status, dict(response.getheaders()), response.read(MAX_BODY_BYTES)
    finally:
        connection.close()


class UnofficialProvider:
    """Méthode de vérification non officielle (protocole AvailabilityProvider)."""

    name = SOURCE
    documentation_url = DOCUMENTATION_URL
    confirmation = Confirmation.UNOFFICIAL

    def __init__(self, timeout: float) -> None:
        self._timeout = timeout

    async def check(self, username: str) -> CheckResult:
        try:
            status, headers, body = await asyncio.to_thread(_post, username, self._timeout)
        except (OSError, http.client.HTTPException) as exc:
            raise ProviderNetworkError(str(exc) or type(exc).__name__) from exc
        return interpret(status, headers, body)
