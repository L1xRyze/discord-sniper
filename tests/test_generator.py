"""Validation, génération, filtres et classement."""

from __future__ import annotations

import itertools
import random

import pytest

from errors import GenerationError
from username_generator import (
    MAX_COUNT,
    Filters,
    Preferences,
    UsernameGenerator,
    rank,
    score,
)
from validation import is_valid, normalize


@pytest.mark.parametrize(
    "name", ["ab", "a.b", "_a_", "a__b", ".a", "123", "x" * 32, "everyone1", "nova.luna_9"]
)
def test_valid_names(name: str) -> None:
    assert is_valid(name)


@pytest.mark.parametrize(
    "name",
    ["", "a", "x" * 33, "ABC", "éèà", "a b", "a-b", "a@b", "a#b", "a:b", "```", "a..b",
     "mydiscord", "discord", "everyone", "here", "ａｂｃ", "٣٤", "a\n", "a\u200bb"],
)  # fmt: skip
def test_invalid_names(name: str) -> None:
    assert not is_valid(name)


def test_normalize() -> None:
    assert normalize("  NoVa ") == "nova"
    # Le signe kelvin ne doit pas devenir un « k » ASCII.
    assert not is_valid(normalize("King"))


def test_combinations_are_bounded_unique_and_valid() -> None:
    generator = UsernameGenerator(1)
    names = list(generator.generate_combinations(max_count=1000))
    assert len(names) == len(set(names)) == 15 * 15
    assert all(map(is_valid, names))
    assert len(list(generator.generate_combinations(max_count=7))) == 7
    assert set(generator.generate_combinations(["a"], ["b"], separators=["_", "."])) == {
        "a_b", "a.b",
    }  # fmt: skip


def test_affixes_numbers_leet_repeats() -> None:
    g = UsernameGenerator(1)
    assert set(g.generate_affixes(["fox"], ["its"], ["x"])) == {"itsfox", "foxx", "itsfoxx"}
    assert list(g.generate_with_numbers(["fox", "owl"], max_count=4)) == [
        "fox0", "owl0", "fox1", "owl1",
    ]  # fmt: skip
    assert set(g.generate_leet_variations(["sea"])) == {
        "5ea", "s3a", "se4", "53a", "5e4", "s34", "534",
    }  # fmt: skip
    assert list(g.generate_repeats(["fox"], 2)) == ["ffox", "foox", "foxx"]
    with pytest.raises(GenerationError):
        g.generate_repeats(["fox"], 99)


def test_short_names_alternate_vowels_and_consonants() -> None:
    names = list(UsernameGenerator(1).generate_short(4, 50))
    assert len(names) == 50
    vowels = set("aeiouy")
    assert all((a in vowels) != (b in vowels) for n in names for a, b in itertools.pairwise(n))


def test_random_is_unique_and_reproducible() -> None:
    first = list(UsernameGenerator(7).generate_random(3, 5000))
    assert len(set(first)) == 5000
    assert first == list(UsernameGenerator(7).generate_random(3, 5000))
    assert len(list(UsernameGenerator(7).generate_random(32, 10))) == 10
    letters = UsernameGenerator(7).generate_random(5, 100, include_digits=False)
    assert all(n.isalpha() for n in letters)


def test_seed_does_not_touch_global_random() -> None:
    random.seed(1)
    expected = random.random()
    random.seed(1)
    list(UsernameGenerator(99).generate_random(4, 10))
    assert random.random() == expected


def test_every_pattern_is_used() -> None:
    names = list(UsernameGenerator(1).generate_patterns(["a{digit}", "b{digit}"], 10))
    assert sum(n.startswith("a") for n in names) == 5
    assert sum(n.startswith("b") for n in names) == 5


def test_constant_pattern_does_not_loop() -> None:
    assert list(UsernameGenerator(1).generate_patterns(["nova"], 1000)) == ["nova"]


def test_exhausted_space_stops() -> None:
    assert len(list(UsernameGenerator(1).generate_patterns(["x{digit}"], 1000))) == 10


def test_impossible_filter_stops() -> None:
    generator = UsernameGenerator(1, Filters(min_length=20))
    assert list(generator.generate_random(8, 10)) == []


@pytest.mark.parametrize("pattern", ["", "{inconnu}", "a{digit", "a}b"])
def test_bad_patterns(pattern: str) -> None:
    with pytest.raises(GenerationError):
        list(UsernameGenerator(1).generate_patterns([pattern]))


@pytest.mark.parametrize("count", [0, -1, MAX_COUNT + 1])
def test_count_is_limited(count: int) -> None:
    with pytest.raises(GenerationError):
        UsernameGenerator(1).generate_random(8, count)


def test_filters() -> None:
    filters = Filters(3, 5, frozenset("abc123"), frozenset("3"))
    names = list(UsernameGenerator(1, filters).filter_valid(["ab", "abc", "ab3", "abcd", "ABC"]))
    assert names == ["abc"]
    for bad in ((5, 3), (1, 5), (2, 33)):
        with pytest.raises(GenerationError):
            Filters(*bad)
    with pytest.raises(GenerationError):
        Filters(allowed=frozenset("a"), forbidden=frozenset("a"))


def test_custom_words() -> None:
    assert set(UsernameGenerator(1, words=["kiwi"]).generate_patterns(["{word}x"])) == {"kiwix"}


def test_ranking_prefers_short_readable_and_wanted() -> None:
    assert score("nova") > score("novastormblade")
    assert score("nova") > score("n0v4")
    assert score("nova") > score("xkqz")
    assert score("nova") > score("n_v.a")
    assert score("novawolf", Preferences(("wolf",))) > score("novabear", Preferences(("wolf",)))
    assert score("zenox", Preferences(starts_with="z")) > score("xenoz", Preferences(starts_with="z"))
    assert all(0 <= score(n) <= 100 for n in ("ab", "x" * 32, "1.2_3.4_5", ""))
    assert [n for n, _ in rank(["zeno", "nova"])] == ["zeno", "nova"]  # égalité
    assert [n for n, _ in rank(["zzzz9999", "nova"])] == ["nova", "zzzz9999"]
