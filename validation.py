"""Règles publiques de format des pseudos Discord.

Sources :
- https://docs.discord.com/developers/resources/user#usernames-and-nicknames
- https://support.discord.com/hc/en-us/articles/12620128861463

Discord indique appliquer aussi des règles non publiées : un format valide ici
ne garantit ni l'acceptation, ni la disponibilité du pseudo.
"""

from __future__ import annotations

import string

MIN_LENGTH = 2
MAX_LENGTH = 32
ALLOWED_CHARS = frozenset(string.ascii_lowercase + string.digits + "._")
FORBIDDEN_SUBSTRINGS = ("discord",)
RESERVED_NAMES = frozenset({"everyone", "here"})


def normalize(username: str) -> str:
    """Retire les espaces de bord et met en minuscules (ASCII seulement).

    Le texte non ASCII est laissé tel quel : `lower()` transformerait certains
    caractères Unicode (signe kelvin, par exemple) en lettres ASCII valides.
    """
    cleaned = username.strip()
    return cleaned.lower() if cleaned.isascii() else cleaned


def validation_error(username: str) -> str | None:
    """Raison du refus d'un pseudo déjà normalisé, ou None s'il est valide."""
    if not MIN_LENGTH <= len(username) <= MAX_LENGTH:
        return f"longueur {len(username)} hors de {MIN_LENGTH}-{MAX_LENGTH}"
    forbidden = sorted(set(username) - ALLOWED_CHARS)
    if forbidden:
        return "caractères interdits : " + " ".join(repr(c) for c in forbidden)
    if ".." in username:
        return "deux points consécutifs"
    for substring in FORBIDDEN_SUBSTRINGS:
        if substring in username:
            return f"contient « {substring} »"
    if username in RESERVED_NAMES:
        return "nom réservé"
    return None


def is_valid(username: str) -> bool:
    return validation_error(username) is None
