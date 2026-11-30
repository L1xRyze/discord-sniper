"""Génération et classement de pseudos candidats.

Toutes les générations sont finies : elles s'arrêtent à `max_count` résultats, à
l'épuisement des combinaisons, ou après MAX_ATTEMPTS essais.
"""

from __future__ import annotations

import itertools
import math
import random
import re
import string
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import ClassVar, Self

from errors import GenerationError
from validation import (
    ALLOWED_CHARS,
    FORBIDDEN_SUBSTRINGS,
    MAX_LENGTH,
    MIN_LENGTH,
    RESERVED_NAMES,
    normalize,
    validation_error,
)

MAX_COUNT = 10_000
MAX_ATTEMPTS = 200_000
FORMAT_BLOCK = 4096
VOWELS = "aeiouy"
CONSONANTS = "bcdfghjklmnpqrstvwxz"


@dataclass(frozen=True, slots=True)
class Filters:
    """Critères que chaque pseudo doit respecter."""

    min_length: int = MIN_LENGTH
    max_length: int = MAX_LENGTH
    allowed: frozenset[str] = ALLOWED_CHARS
    forbidden: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not MIN_LENGTH <= self.min_length <= self.max_length <= MAX_LENGTH:
            raise GenerationError(
                f"longueurs invalides : {MIN_LENGTH} <= min <= max <= {MAX_LENGTH}"
            )
        if not (self.allowed & ALLOWED_CHARS) - self.forbidden:
            raise GenerationError("les filtres n'autorisent aucun caractère")

    def accepts(self, username: str) -> bool:
        chars = set(username)
        return (
            self.min_length <= len(username) <= self.max_length
            and chars <= self.allowed
            and not chars & self.forbidden
            and validation_error(username) is None
        )


@dataclass(frozen=True, slots=True)
class NameFormat:
    """Longueur exacte et alphabet : `3L` (lettres), `4C` (lettres et chiffres)."""

    length: int
    letters_only: bool

    @classmethod
    def parse(cls, raw: str) -> Self:
        match = re.fullmatch(r"([0-9]{1,2})([LC])", raw.strip().upper())
        if match is None or not MIN_LENGTH <= int(match[1]) <= MAX_LENGTH:
            raise GenerationError(
                f"format inconnu : {raw!r} (longueur {MIN_LENGTH}-{MAX_LENGTH} suivie de L"
                " ou C, par exemple 3L ou 4C)"
            )
        return cls(int(match[1]), match[2] == "L")

    def __str__(self) -> str:
        return f"{self.length}{'L' if self.letters_only else 'C'}"

    @property
    def alphabet(self) -> str:
        return string.ascii_lowercase + ("" if self.letters_only else string.digits)

    @property
    def size(self) -> int:
        return int(len(self.alphabet) ** self.length)

    def accepts(self, username: str) -> bool:
        return len(username) == self.length and set(username) <= set(self.alphabet)


@dataclass(frozen=True, slots=True)
class Preferences:
    """Préférences de classement de l'utilisateur."""

    contains: tuple[str, ...] = ()
    starts_with: str = ""


class UsernameGenerator:
    """Génère des pseudos valides et sans doublon."""

    ADJECTIVES = (
        "cool", "dark", "fast", "wild", "bold", "swift", "sharp", "brave",
        "lucky", "magic", "neon", "cyber", "pixel", "quantum", "atomic",
    )  # fmt: skip
    NOUNS = (
        "wolf", "blade", "shadow", "storm", "fire", "ice", "star", "moon",
        "dragon", "phoenix", "tiger", "hawk", "fox", "bear", "eagle",
    )  # fmt: skip
    LEET_MAP: ClassVar[dict[str, str]] = {
        "a": "4", "b": "8", "e": "3", "i": "1", "o": "0", "s": "5", "t": "7", "l": "1",
    }  # fmt: skip

    def __init__(
        self,
        seed: int | None = None,
        filters: Filters | None = None,
        words: Sequence[str] | None = None,
    ) -> None:
        self._random = random.Random(seed)
        self.filters = filters or Filters()
        self.words = tuple(words) if words else self.NOUNS

    # --- Stratégies -------------------------------------------------------

    def generate_combinations(
        self,
        prefixes: Sequence[str] | None = None,
        suffixes: Sequence[str] | None = None,
        max_count: int = 100,
        separators: Sequence[str] = ("",),
    ) -> Iterator[str]:
        """Combinaisons préfixe + séparateur + suffixe, en ordre mélangé."""
        return self._bounded(
            self._draw([prefixes or self.ADJECTIVES, separators, suffixes or self.words]),
            max_count,
        )

    def generate_affixes(
        self,
        base_names: Sequence[str],
        prefixes: Sequence[str] = (),
        suffixes: Sequence[str] = (),
        max_count: int = 100,
    ) -> Iterator[str]:
        """Mots de base, avec préfixe et/ou suffixe facultatifs."""
        parts = itertools.product(("", *prefixes), base_names, ("", *suffixes))
        names = ("".join(p) for p in parts if p[0] or p[2])
        return self._bounded(names, max_count)

    def generate_with_numbers(
        self,
        base_names: Sequence[str],
        num_range: range = range(100),
        max_count: int = 100,
    ) -> Iterator[str]:
        """Variantes numériques, en alternant les mots de base."""
        names = (f"{name}{num}" for num in num_range for name in base_names)
        return self._bounded(names, max_count)

    def generate_leet_variations(
        self, base_names: Sequence[str], max_count: int = 100
    ) -> Iterator[str]:
        """Remplacements de lettres par des chiffres, simples puis multiples."""

        def variations(raw: str) -> Iterator[str]:
            name = normalize(raw)
            positions = [i for i, c in enumerate(name) if c in self.LEET_MAP]
            for size in range(1, min(len(positions), 4) + 1):
                for chosen in itertools.combinations(positions, size):
                    yield "".join(
                        self.LEET_MAP[c] if i in chosen else c for i, c in enumerate(name)
                    )

        return self._bounded(_round_robin(map(variations, base_names)), max_count)

    def generate_repeats(
        self, base_names: Sequence[str], max_repeat: int = 3, max_count: int = 100
    ) -> Iterator[str]:
        """Répète un caractère à la fois : fox -> ffox, foox, foxx, fffox..."""
        if not 2 <= max_repeat <= 5:
            raise GenerationError("la répétition doit être comprise entre 2 et 5")

        def names() -> Iterator[str]:
            for times in range(2, max_repeat + 1):
                for raw in base_names:
                    name = normalize(raw)
                    for i, char in enumerate(name):
                        yield name[:i] + char * times + name[i + 1 :]

        return self._bounded(names(), max_count)

    def generate_short(self, length: int = 4, max_count: int = 100) -> Iterator[str]:
        """Pseudos courts et prononçables (consonnes et voyelles alternées)."""
        _check_length(length)
        tokens = ("{consonant}", "{vowel}")
        patterns = ["".join(tokens[(i + k) % 2] for i in range(length)) for k in (0, 1)]
        return self.generate_patterns(patterns, max_count)

    def generate_random(
        self, length: int = 8, count: int = 50, include_digits: bool = True
    ) -> Iterator[str]:
        """Pseudos aléatoires, sans répétition."""
        _check_length(length)
        token = "{any}" if include_digits else "{letter}"
        return self.generate_patterns([token * length], count)

    def generate_patterns(self, patterns: Sequence[str], max_count: int = 100) -> Iterator[str]:
        """Pseudos tirés de motifs, en alternant équitablement les motifs.

        Jetons : {word} {adj} {num} {digit} {letter} {vowel} {consonant} {any}.
        """
        if not patterns:
            raise GenerationError("aucun motif fourni")
        draws = [self._draw(self._parse_pattern(p)) for p in patterns]
        return self._bounded(_round_robin(draws), max_count)

    def generate_formats(self, formats: Sequence[NameFormat]) -> Iterator[str]:
        """Tous les pseudos des formats, une fois chacun, en ordre mélangé.

        Produits à la demande et sans mémoriser les précédents : la mémoire utilisée
        ne dépend pas du nombre de pseudos. Les formats alternent.
        """
        chosen = tuple(dict.fromkeys(formats))
        if not chosen:
            raise GenerationError("aucun format sélectionné")
        letters = {f.length for f in chosen if f.letters_only}
        streams = []
        for f in chosen:
            names = self._cover(f)
            if not f.letters_only and f.length in letters:
                # 3L contient déjà les pseudos de 3C qui n'ont que des lettres.
                names = (n for n in names if not n.isalpha())
            streams.append(names)
        merged = streams[0] if len(streams) == 1 else _round_robin(streams)
        return filter(self._accepts_format, merged)

    def _accepts_format(self, name: str) -> bool:
        # Longueur et alphabet sont déjà garantis par le format.
        if name in RESERVED_NAMES or any(s in name for s in FORBIDDEN_SUBSTRINGS):
            return False
        return self.filters == _NO_FILTER or self.filters.accepts(name)

    def _cover(self, fmt: NameFormat) -> Iterator[str]:
        """Parcourt tout l'espace sans répétition, par un pas premier avec sa taille.

        Chaque bloc est ensuite mélangé, pour que le pas ne se voie pas.
        """
        total, alphabet = fmt.size, fmt.alphabet
        pairs = [a + b for a in alphabet for b in alphabet]
        offset, step = self._random.randrange(total), 0
        while math.gcd(step, total) != 1:
            step = self._random.randrange(total // 4, total - total // 4)
        start = 0
        while start < total:
            stop = min(start + FORMAT_BLOCK, total)
            block = [(offset + step * i) % total for i in range(start, stop)]
            self._random.shuffle(block)
            for index in block:
                name = ""
                for _ in range(fmt.length // 2):
                    index, position = divmod(index, len(pairs))
                    name += pairs[position]
                yield name + alphabet[index] if fmt.length % 2 else name
            start = stop

    def filter_valid(self, candidates: Iterable[str]) -> Iterator[str]:
        """Ne garde que les pseudos conformes aux filtres, sans doublon."""
        seen: set[str] = set()
        for raw in candidates:
            name = normalize(raw)
            if name not in seen and self.filters.accepts(name):
                seen.add(name)
                yield name

    # --- Outils -----------------------------------------------------------

    def _bounded(self, names: Iterable[str], max_count: int) -> Iterator[str]:
        if not 1 <= max_count <= MAX_COUNT:
            raise GenerationError(f"le nombre de pseudos doit être entre 1 et {MAX_COUNT}")
        attempts = itertools.islice(names, MAX_ATTEMPTS)
        return itertools.islice(self.filter_valid(attempts), max_count)

    def _parse_pattern(self, pattern: str) -> list[Sequence[str]]:
        tokens: dict[str, Sequence[str]] = {
            "word": self.words,
            "adj": self.ADJECTIVES,
            "num": [str(n) for n in range(1, 1000)],
            "digit": string.digits,
            "letter": string.ascii_lowercase,
            "vowel": VOWELS,
            "consonant": CONSONANTS,
            "any": string.ascii_lowercase + string.digits,
        }
        pools: list[Sequence[str]] = []
        for part in re.split(r"(\{[^{}]*\})", pattern):
            if not part:
                continue
            if part.startswith("{") and part.endswith("}"):
                name = part[1:-1]
                if name not in tokens:
                    raise GenerationError(
                        f"jeton inconnu {part} (disponibles : {', '.join(tokens)})"
                    )
                pools.append(tokens[name])
            elif "{" in part or "}" in part:
                raise GenerationError(f"accolade non fermée dans le motif : {pattern}")
            else:
                pools.append((part,))
        if not pools:
            raise GenerationError("motif vide")
        return pools

    def _draw(self, pools: Sequence[Sequence[str]]) -> Iterator[str]:
        """Tire des combinaisons au hasard, sans boucle infinie."""
        total = math.prod(len(p) for p in pools)
        if total <= MAX_ATTEMPTS:
            indexes: Iterable[int] = self._random.sample(range(total), total)
        else:
            indexes = (self._random.randrange(total) for _ in range(MAX_ATTEMPTS))
        for index in indexes:
            chosen: list[str] = []
            for pool in pools:
                index, position = divmod(index, len(pool))
                chosen.append(pool[position])
            yield "".join(chosen)


_NO_FILTER = Filters()


def _check_length(length: int) -> None:
    if not MIN_LENGTH <= length <= MAX_LENGTH:
        raise GenerationError(f"longueur hors de {MIN_LENGTH}-{MAX_LENGTH}")


def _round_robin(iterators: Iterable[Iterator[str]]) -> Iterator[str]:
    active = list(iterators)
    while active:
        for iterator in list(active):
            try:
                yield next(iterator)
            except StopIteration:
                active.remove(iterator)


# --- Classement -----------------------------------------------------------


def score(username: str, preferences: Preferences | None = None) -> int:
    """Note de 0 à 100 : brièveté (45), lisibilité (35), préférences (20).

    Sans préférence exprimée, les 20 points sont accordés à tous.
    """
    prefs = preferences or Preferences()
    brevity = 45 * (MAX_LENGTH - min(len(username), MAX_LENGTH)) / (MAX_LENGTH - MIN_LENGTH)
    wanted = [normalize(w) in username for w in prefs.contains]
    if prefs.starts_with:
        wanted.append(username.startswith(normalize(prefs.starts_with)))
    match = sum(wanted) / len(wanted) if wanted else 1.0
    return max(0, min(100, round(brevity + 35 * _readability(username) + 20 * match)))


def _readability(username: str) -> float:
    """1 = facile à lire ; pénalise chiffres, séparateurs et suites de consonnes."""
    if not username:
        return 0.0
    value = 1.0
    value -= 0.5 * sum(c.isdigit() for c in username) / len(username)
    value -= 0.15 * sum(c in "._" for c in username)
    runs = re.findall(f"[{CONSONANTS}]+", username)
    value -= 0.15 * max(0, max(map(len, runs), default=0) - 2)
    value -= 0.15 * len(re.findall(r"(.)\1", username))
    if not any(c in VOWELS for c in username):
        value -= 0.3
    return max(0.0, value)


def rank(
    usernames: Iterable[str], preferences: Preferences | None = None
) -> list[tuple[str, int]]:
    """Pseudos triés du meilleur au moins bon, avec leur note.

    À égalité, l'ordre de génération (aléatoire) est conservé.
    """
    scored = [(name, score(name, preferences)) for name in usernames]
    return sorted(scored, key=lambda item: (-item[1], len(item[0])))
