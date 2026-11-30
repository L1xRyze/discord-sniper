"""Recherche automatique : réponses simulées, aucune requête réelle."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
import tracemalloc
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import Clock, FakeProvider, confirmed

import sniper
import unofficial_check
from config import Settings
from errors import GenerationError, ProviderBlocked, ProviderNetworkError, ProviderRateLimited
from importers import NewCandidate
from models import CheckResult, Confirmation, Status
from search import CATEGORY, MAX_CONSECUTIVE_FAILURES, Search, SearchOptions, SearchReport
from storage import UsernameStorage
from username_generator import Filters, NameFormat, UsernameGenerator
from validation import is_valid
from verification import CheckService, VerificationEngine

ROOT = Path(__file__).resolve().parent.parent
L3, L4, C3, C4 = map(NameFormat.parse, ("3L", "4L", "3C", "4C"))


def taken(_name: str) -> CheckResult:
    return confirmed(Status.TAKEN)


# --- Formats ------------------------------------------------------------------


def test_parse_formats() -> None:
    assert NameFormat.parse("3L") == NameFormat(3, True)
    assert NameFormat.parse(" 12c ") == NameFormat(12, False)
    assert [str(f) for f in (L3, C4)] == ["3L", "4C"]


@pytest.mark.parametrize("raw", ["", "L", "3", "3X", "L3", "1L", "33C", "0C", "-3L", "3LL", "٣L"])
def test_bad_formats(raw: str) -> None:
    with pytest.raises(GenerationError):
        NameFormat.parse(raw)


def test_accepts() -> None:
    assert L3.accepts("abc") and not L3.accepts("ab1") and not L3.accepts("abcd")
    assert C3.accepts("abc") and C3.accepts("4kh") and not C3.accepts("a_b")


@pytest.mark.parametrize("fmt", [L3, L4, C3, C4, NameFormat(6, False), NameFormat(5, True)])
def test_generated_names_match_the_format(fmt: NameFormat) -> None:
    names = list(itertools.islice(UsernameGenerator(1).generate_formats([fmt]), 2000))
    assert len(set(names)) == 2000
    assert all(map(fmt.accepts, names))
    used = set("".join(names))
    assert used == set(fmt.alphabet)  # variété : tous les caractères apparaissent
    firsts = {n[0] for n in names[:200]}
    assert len(firsts) > 15


def test_formats_alternate_without_duplicates() -> None:
    names = list(itertools.islice(UsernameGenerator(1).generate_formats([L3, C4]), 1000))
    assert len(set(names)) == 1000
    assert [len(n) for n in names[:6]] == [3, 4, 3, 4, 3, 4]
    assert list(itertools.islice(UsernameGenerator(1).generate_formats([L3, C4]), 9)) == names[:9]
    assert list(itertools.islice(UsernameGenerator(2).generate_formats([L3, C4]), 9)) != names[:9]


def test_overlapping_formats_never_repeat_and_end() -> None:
    names = list(UsernameGenerator(1).generate_formats([NameFormat(2, True), NameFormat(2, False)]))
    assert len(names) == len(set(names)) == 36**2


@pytest.mark.parametrize("seed", range(3))
def test_the_whole_space_is_covered_exactly_once(seed: int) -> None:
    """4L dépasse l'ancienne limite de 200 000 tirages ; seul « here » est refusé."""
    count, unique = 0, set()
    for name in UsernameGenerator(seed).generate_formats([L4]):
        count += 1
        unique.add(name)
    assert count == len(unique) == 26**4 - 1 and "here" not in unique


def test_letter_names_are_not_generated_twice() -> None:
    names = list(UsernameGenerator(1).generate_formats([C3, L3, C3]))
    assert len(names) == len(set(names)) == 36**3


def test_order_looks_random() -> None:
    names = list(itertools.islice(UsernameGenerator(1).generate_formats([L4]), 3000))
    steps = {
        sum((ord(x) - ord(y)) * 26**i for i, (x, y) in enumerate(zip(a, b, strict=True)))
        for a, b in itertools.pairwise(names)
    }
    assert len(steps) > 1500  # aucun écart constant entre deux pseudos voisins
    assert names != sorted(names)


def test_generation_is_lazy_and_constant_in_memory() -> None:
    tracemalloc.start()
    names = UsernameGenerator(1).generate_formats([NameFormat(32, False)])
    for _ in itertools.islice(names, 100_000):
        pass
    peak = tracemalloc.get_traced_memory()[1]
    tracemalloc.stop()
    assert peak < 3_000_000


def test_fast_filter_matches_the_full_validation() -> None:
    generator = UsernameGenerator(1)
    names = ["here", "abcd", "everyone", "everyon1", "discord", "xdiscord", "disc0rd"]
    assert [generator._accepts_format(n) for n in names] == [is_valid(n) for n in names]
    strict = UsernameGenerator(1, Filters(forbidden=frozenset("a")))
    assert all("a" not in n for n in strict.generate_formats([L3]))


def test_no_format() -> None:
    with pytest.raises(GenerationError):
        UsernameGenerator(1).generate_formats([])


# --- Moteur -------------------------------------------------------------------


class Run:
    """Une recherche sur horloge simulée, avec ce qu'elle a affiché."""

    def __init__(
        self, storage: UsernameStorage, provider: FakeProvider, clock: Clock, options: SearchOptions
    ) -> None:
        settings = Settings(min_request_interval_seconds=30)
        self.service = CheckService(
            storage, VerificationEngine(provider, 1), settings, clock=clock
        )
        self.waits: list[float] = []
        self.shown: list[str] = []

        async def instant_pause(seconds: float) -> bool:
            clock.now += max(0.0, seconds)
            return self.service.stop.is_set()

        self.service.pause = instant_pause  # type: ignore[method-assign]
        self.search = Search(
            self.service,
            UsernameGenerator(1),
            options,
            on_result=lambda name, _result, _report: self.shown.append(name),
            on_wait=self.waits.append,
        )

    def __call__(self) -> SearchReport:
        return asyncio.run(self.search.run())


def options(**changes: object) -> SearchOptions:
    values: dict[str, object] = {"formats": (L3, C4), "max_generated": 1000, "max_checks": 10}
    return SearchOptions(**(values | changes))  # type: ignore[arg-type]


def test_results_are_counted_and_stored(storage: UsernameStorage, clock: Clock) -> None:
    outcomes = iter(
        [
            confirmed(Status.AVAILABLE),
            confirmed(Status.TAKEN),
            CheckResult(Status.UNKNOWN, "x"),
            ProviderNetworkError("coupé"),
            CheckResult(Status.INVALID, "x"),
        ]
    )
    provider = FakeProvider(lambda _: next(outcomes))
    run = Run(storage, provider, clock, options(max_checks=5))
    report = run()
    assert (report.generated, report.checked, report.requests) == (5, 5, 5)
    for status in (
        Status.AVAILABLE, Status.TAKEN, Status.UNKNOWN, Status.ERROR, Status.INVALID,
    ):  # fmt: skip
        assert report.count(status) == 1
    assert report.found == provider.calls[:1] and run.shown == provider.calls
    assert not report.failed and "vérifications" in report.end_reason
    found = storage.available(ttl_seconds=1e6, now=clock())
    assert [c.username for c in found] == report.found
    assert CATEGORY in found[0].categories
    assert len(storage.history(report.found[0])) == 2
    assert len(storage.errors()) == 1


def test_requests_stay_thirty_seconds_apart(storage: UsernameStorage, clock: Clock) -> None:
    times: list[float] = []

    def behaviour(_name: str) -> CheckResult:
        times.append(clock())
        return confirmed(Status.TAKEN)

    Run(storage, FakeProvider(behaviour), clock, options(max_checks=20))()
    assert len(times) == 20
    assert all(b - a >= 30 for a, b in itertools.pairwise(times))


def test_generation_limit(storage: UsernameStorage, clock: Clock) -> None:
    report = Run(storage, FakeProvider(taken), clock, options(max_generated=3))()
    assert report.generated == 3 and "générations" in report.end_reason


def test_without_limit_ends_when_exhausted(storage: UsernameStorage, clock: Clock) -> None:
    ignored = {a + b for a in L3.alphabet for b in L3.alphabet} - {"zz", "qx"}
    provider = FakeProvider(taken)
    report = Run(
        storage,
        provider,
        clock,
        options(
            formats=(NameFormat(2, True),),
            max_generated=0,
            max_checks=0,
            ignored=frozenset(ignored),
        ),
    )()
    assert sorted(provider.calls) == ["qx", "zz"]
    assert report.skipped == 674 and "épuisés" in report.end_reason


def test_known_names_are_skipped_unless_recheck(storage: UsernameStorage, clock: Clock) -> None:
    first = FakeProvider(taken)
    Run(storage, first, clock, options())()
    second = FakeProvider(taken)
    report = Run(storage, second, clock, options())()  # même graine
    assert not set(first.calls) & set(second.calls) and report.skipped == 10
    third = FakeProvider(taken)
    Run(storage, third, clock, options(skip_checked=False))()
    assert third.calls == first.calls


def test_removed_names_are_never_checked(storage: UsernameStorage, clock: Clock) -> None:
    first = FakeProvider(taken)
    Run(storage, first, clock, options())()
    for name in first.calls:
        storage.remove(name)
    again = FakeProvider(taken)
    Run(storage, again, clock, options(skip_checked=False))()
    assert not set(first.calls) & set(again.calls)


def test_rate_limit_is_waited_then_same_name_retried(
    storage: UsernameStorage, clock: Clock
) -> None:
    times: list[float] = []

    def behaviour(_name: str) -> object:
        times.append(clock())
        return ProviderRateLimited(1800) if len(times) == 1 else confirmed(Status.TAKEN)

    provider = FakeProvider(behaviour)
    run = Run(storage, provider, clock, options(max_checks=3))
    report = run()
    assert provider.calls[0] == provider.calls[1] != provider.calls[2]
    assert times[1] - times[0] >= 1800 and run.waits == [1800]
    assert (report.limited, report.checked, report.requests) == (1, 2, 3)


def test_rate_limits_count_toward_the_maximum(storage: UsernameStorage, clock: Clock) -> None:
    provider = FakeProvider(lambda _: ProviderRateLimited(60))
    report = Run(storage, provider, clock, options(max_checks=2))()
    assert len(provider.calls) == 2 and not report.failed
    assert "vérifications" in report.end_reason


def test_existing_pause_is_respected(storage: UsernameStorage, clock: Clock) -> None:
    storage.set_meta("rate_limited_until", repr(clock() + 500))
    start = clock()
    run = Run(storage, FakeProvider(taken), clock, options(max_checks=1))
    run()
    assert run.waits == [500] and clock() >= start + 500


def test_pause_set_by_another_process_is_not_a_request(
    storage: UsernameStorage, clock: Clock
) -> None:
    provider = FakeProvider(taken)
    run = Run(storage, provider, clock, options(max_checks=1))
    real, calls = run.service.pause, 0

    async def pause(seconds: float) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:  # limite posée pendant l'attente du créneau
            storage.set_meta("rate_limited_until", repr(clock() + 100))
        return await real(seconds)

    run.service.pause = pause  # type: ignore[method-assign]
    report = run()
    assert run.waits == [100] and len(provider.calls) == 1
    assert (report.requests, report.limited) == (1, 0)


def test_refusal_stops_at_once(storage: UsernameStorage, clock: Clock) -> None:
    provider = FakeProvider(lambda _: ProviderBlocked("accès refusé (403)", 3600))
    run = Run(storage, provider, clock, options())
    report = run()
    assert len(provider.calls) == 1 and report.failed
    assert report.end_reason == "refus de Discord : accès refusé (403)"
    assert run.service.rate_limit_remaining() == 3600


@pytest.mark.parametrize("error", [ProviderNetworkError("x"), ProviderRateLimited(60)])
def test_repeated_failures_stop(
    storage: UsernameStorage, clock: Clock, error: Exception
) -> None:
    provider = FakeProvider(lambda _: error)
    report = Run(storage, provider, clock, options(max_checks=0))()
    assert len(provider.calls) == MAX_CONSECUTIVE_FAILURES and report.failed


def test_success_resets_failures(storage: UsernameStorage, clock: Clock) -> None:
    turn = itertools.count()
    provider = FakeProvider(
        lambda _: confirmed(Status.TAKEN) if next(turn) % 4 == 3 else ProviderNetworkError("x")
    )
    report = Run(storage, provider, clock, options(max_checks=20))()
    assert len(provider.calls) == 20 and not report.failed


def test_stop_keeps_results_and_resumes_the_pending_name(
    storage: UsernameStorage, clock: Clock
) -> None:
    provider = FakeProvider(taken)
    run = Run(storage, provider, clock, options())
    real = run.service.pause

    async def pause(seconds: float) -> bool:
        if len(provider.calls) == 2:
            run.service.stop.set()
        return await real(seconds)

    run.service.pause = pause  # type: ignore[method-assign]
    report = run()
    assert report.end_reason == "arrêt demandé" and report.checked == 2
    waiting = [c.username for c in storage.list_candidates(status=Status.UNKNOWN)]
    assert len(waiting) == 1 and waiting[0] not in provider.calls

    again = FakeProvider(taken)
    resumed = Run(storage, again, clock, options(max_checks=1))
    resumed.search.generator = UsernameGenerator(2)  # autre tirage : seule la reprise le redonne
    resumed()
    assert again.calls == waiting


def test_saved_names_form_a_queue_by_priority(storage: UsernameStorage, clock: Clock) -> None:
    storage.add_candidates(
        [NewCandidate(n, p, (CATEGORY,)) for n, p in (("aaa", 10), ("bbb", 90), ("ccccc", 99))],
        source="t",
    )
    storage.add_candidates([NewCandidate("ddd")], source="autre origine")
    provider = FakeProvider(taken)
    Run(storage, provider, clock, options(max_checks=2))()
    assert provider.calls == ["bbb", "aaa"]  # ccccc n'a pas un format demandé


def test_queued_name_is_not_drawn_again(storage: UsernameStorage, clock: Clock) -> None:
    storage.add_candidates([NewCandidate("ab", None, (CATEGORY,))], source="t")
    provider = FakeProvider(lambda _: CheckResult(Status.UNKNOWN, "non concluant"))
    formats = (NameFormat(2, True),)
    Run(storage, provider, clock, options(formats=formats, max_checks=0, max_generated=0))()
    assert len(provider.calls) == len(set(provider.calls)) == 26**2


def test_failed_name_is_retried_only_when_due(storage: UsernameStorage, clock: Clock) -> None:
    Run(storage, FakeProvider(lambda _: ProviderNetworkError("x")), clock, options(max_checks=1))()
    failed = storage.list_candidates(status=Status.ERROR)[0].username
    assert storage.pending(CATEGORY, clock()) == []
    clock.now += 10_000
    assert storage.pending(CATEGORY, clock()) == [failed]


def test_name_decided_elsewhere_during_the_wait_is_not_sent(
    storage: UsernameStorage, clock: Clock
) -> None:
    provider = FakeProvider(taken)
    run = Run(storage, provider, clock, options(max_checks=1))
    real, other = run.service.pause, []

    async def pause(seconds: float) -> bool:
        if not other:  # une autre recherche tranche ce pseudo pendant l'attente
            name = storage.list_candidates(status=Status.UNKNOWN)[0].username
            other.append(name)
            storage.apply_result(name, confirmed(Status.TAKEN), at=clock())
        return await real(seconds)

    run.service.pause = pause  # type: ignore[method-assign]
    report = run()
    assert len(provider.calls) == 1 and other[0] not in provider.calls
    assert (report.skipped, report.requests) == (1, 1)


def test_two_searches_never_check_the_same_name(db_path: str) -> None:
    calls: list[str] = []

    async def both() -> None:
        with UsernameStorage(db_path) as one, UsernameStorage(db_path) as two:
            one.add_candidates(
                [NewCandidate(f"a{i}b", None, (CATEGORY,)) for i in range(10)], source="t"
            )

            def behaviour(name: str) -> CheckResult:
                calls.append(name)
                return confirmed(Status.TAKEN)

            def search(store: UsernameStorage) -> Search:
                settings = Settings(min_request_interval_seconds=1)
                service = CheckService(
                    store, VerificationEngine(FakeProvider(behaviour), 1), settings
                )

                async def short(_seconds: float) -> bool:
                    await asyncio.sleep(0.005)
                    return False

                service.pause = short  # type: ignore[method-assign]
                return Search(
                    service,
                    UsernameGenerator(1),
                    options(formats=(C3,), max_generated=10, max_checks=0),
                    on_result=lambda *_: None,
                    on_wait=lambda _: None,
                )

            await asyncio.gather(search(one).run(), search(two).run())

    asyncio.run(both())
    assert len(calls) == len(set(calls)) == 10


def test_speed_statistics(storage: UsernameStorage, clock: Clock) -> None:
    report = Run(storage, FakeProvider(taken), clock, options(max_checks=11))()
    assert report.ended_at - report.started_at == 300
    assert report.checked_per_hour == pytest.approx(132)
    assert report.generated_per_second > 1000
    assert SearchReport().checked_per_hour == 0


# --- Ligne de commande ----------------------------------------------------------

Cli = Callable[..., tuple[int, str, str]]


@pytest.fixture
def answers(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Discord simulé : un pseudo sur trois est libre ; aucune attente réelle."""
    calls: list[str] = []

    def post(username: str, _timeout: float) -> tuple[int, dict[str, str], bytes]:
        calls.append(username)
        return 200, {}, json.dumps({"taken": len(calls) % 3 != 0}).encode()

    async def pause(service: CheckService, _seconds: float) -> bool:
        return service.stop.is_set()

    monkeypatch.setattr(unofficial_check, "_post", post)
    monkeypatch.setattr(CheckService, "pause", pause)
    return calls


@pytest.fixture
def cli(
    db_path: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> Cli:
    monkeypatch.chdir(tmp_path)
    Path("config.toml").write_text("unofficial_check = true\n", encoding="utf-8")

    def run(*args: str) -> tuple[int, str, str]:
        code = sniper.main(["--db", db_path, *args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


def test_search_end_to_end(cli: Cli, answers: list[str], db_path: str) -> None:
    code, out, _ = cli(
        "generate", "--formats", "3L", "4L", "3C", "4C", "--max-checks", "12", "--seed", "1"
    )
    assert code == 0 and len(answers) == 12
    assert "Formats : 3L 4L 3C 4C" in out and "toutes les 30 s" in out
    assert "ni réservé ni garanti" in out and "sans garantie" in out
    found = [answers[i] for i in (2, 5, 8, 11)]
    assert f"Trouvés : {', '.join(found)}" in out
    assert "générés 12 | vérifiés 12 | disponibles 4 | pris 8 | inconnus 0 | erreurs 0" in out
    assert f"derniers : {', '.join(found)}" in out

    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT username, status, confirmed_by, source FROM candidates ORDER BY id"
    ).fetchall()
    conn.close()
    assert [r[0] for r in rows] == answers
    assert {r[1:] for r in rows} == {
        ("AVAILABLE", "unofficial", "recherche automatique"),
        ("TAKEN", "unofficial", "recherche automatique"),
    }


def test_available_filters_and_exports(cli: Cli, answers: list[str]) -> None:
    cli("generate", "--formats", "3L", "4C", "--max-checks", "12", "--seed", "1")
    found = {answers[i] for i in (2, 5, 8, 11)}
    out = cli("available", "--formats", "3L")[1]
    assert all((f"{name:<32}" in out) == (len(name) == 3) for name in found)

    assert cli("available", "--output", "libres.txt")[0] == 0
    assert set(Path("libres.txt").read_text(encoding="utf-8").split()) == found
    assert cli("available", "--output", "libres.txt")[0] == 1
    assert cli("available", "--output", "libres.txt", "--force")[0] == 0
    rows = json.loads(cli("available", "--format", "json")[1])
    assert {r["username"] for r in rows} == found
    assert {r["confirmed_by"] for r in rows} == {Confirmation.UNOFFICIAL.value}
    assert cli("available", "--formats", "9Z")[0] == 1
    code, out, err = cli("available", "--formats", "9L", "--format", "csv")
    assert code == 0 and out == "" and "Aucune" in err


def test_default_and_disabled_formats(cli: Cli, answers: list[str]) -> None:
    Path("config.toml").write_text(
        'unofficial_check = true\nsearch_formats = ["3L", "5C", "3l"]\n'
        'search_disabled_formats = ["5C"]\nsearch_max_checks = 2\n',
        encoding="utf-8",
    )
    out = cli("generate", "--formats")[1]
    assert "Formats : 3L |" in out and len(answers) == 2
    out = cli("generate", "--formats", "--without-formats", "3L")[1]
    assert "Formats : 5C |" in out
    code, _, err = cli("generate", "--formats", "5C")
    assert code == 1 and "désactivés" in err


def test_ignore_file_and_recheck(cli: Cli, answers: list[str]) -> None:
    base = ("generate", "--formats", "3L", "--seed", "1", "--max-checks")
    cli(*base, "3")
    first = list(answers)
    cli(*base, "2", "--recheck")
    assert answers[3:] == first[:2]
    Path("non.txt").write_text(first[0].upper(), encoding="utf-8")
    cli(*base, "2", "--recheck", "--ignore-file", "non.txt")
    assert answers[5:] == first[1:]
    out = cli(*base, "1")[1]
    assert "ignorés 3" in out and answers[-1] not in first
    Path("config.toml").write_text(
        "unofficial_check = true\nsearch_skip_checked = false\n", encoding="utf-8"
    )
    cli(*base, "1")
    assert answers[-1] == first[0]


def test_unlimited_and_generated_limits(cli: Cli, answers: list[str]) -> None:
    code, out, _ = cli(
        "generate", "--formats", "4C", "--max-checks", "0", "--max-generated", "4"
    )
    assert code == 0 and "vérifications max : sans limite" in out and len(answers) == 4


def test_search_needs_the_method(cli: Cli, answers: list[str]) -> None:
    Path("config.toml").unlink()
    code, _, err = cli("generate", "--formats", "3L")
    assert code == 3 and "unofficial_check = true" in err
    assert answers == [] and "Aucun candidat" in cli("list")[1]


@pytest.mark.parametrize(
    "args",
    [
        ("--formats", "3Z"),
        ("--formats", "3L", "--without-formats", "3L"),
        ("--formats", "3L", "--strategy", "random"),
        ("--formats", "3L", "--save"),
        ("--formats", "3L", "--ignore-file", "absent.txt"),
        ("--max-checks", "3"),
        ("--recheck",),
    ],
)
def test_bad_usage_sends_nothing(cli: Cli, answers: list[str], args: tuple[str, ...]) -> None:
    assert cli("generate", *args)[0] == 1
    assert answers == []


def test_negative_limit_is_refused(cli: Cli) -> None:
    with pytest.raises(SystemExit):
        cli("generate", "--formats", "3L", "--max-checks", "-1")


def test_help_describes_the_search(capsys: pytest.CaptureFixture[str]) -> None:
    for command, names in (
        ("generate", ("--formats", "--without-formats", "--max-generated", "--max-checks",
                      "--recheck", "--ignore-file")),
        ("available", ("--formats", "--output", "--format", "--force")),
    ):  # fmt: skip
        with pytest.raises(SystemExit) as exc:
            sniper.main([command, "--help"])
        out = capsys.readouterr().out
        assert exc.value.code == 0 and all(name in out for name in names)


def test_refusal_gives_an_error_code(
    cli: Cli, answers: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(unofficial_check, "_post", lambda *_: (403, {}, b""))
    code, out, _ = cli("generate", "--formats", "3L")
    assert code == 1 and "accès refusé" in out


def test_offline_generation_needs_no_method(cli: Cli, answers: list[str]) -> None:
    Path("config.toml").unlink()
    code, out, err = cli("generate", "--formats", "3L", "4C", "--no-check", "--max-generated", "50")
    names = out.split()
    assert code == 0 and len(names) == len(set(names)) == 50
    assert all(L3.accepts(n) or C4.accepts(n) for n in names)
    assert "50 pseudo(s)" in err and "/s" in err and "aucune vérification" in err
    assert "Aucun candidat" in cli("list")[1]

    code, out, _ = cli("generate", "--formats", "3L", "--no-check", "--max-generated", "0",
                       "--output", "tous.txt")  # fmt: skip
    assert code == 0 and out == ""
    assert len(Path("tous.txt").read_text(encoding="utf-8").split()) == 26**3
    assert cli("generate", "--formats", "3L", "--no-check", "--output", "tous.txt")[0] == 1
    assert answers == []


def test_offline_names_feed_the_search(cli: Cli, answers: list[str]) -> None:
    code, _, err = cli(
        "generate", "--formats", "5C", "--no-check", "--save", "--max-generated", "8",
        "--category", "lot",
    )  # fmt: skip
    assert code == 0 and "8 pseudo(s) ajouté(s)" in err and answers == []
    queue = [line.split()[0] for line in cli("list", "--category", "lot")[1].splitlines()[1:]]
    assert "File d'attente        : 8" in cli("stats")[1]
    out = cli("generate", "--formats", "5C", "--max-checks", "8")[1]
    assert "File d'attente : 8" in out and set(answers) == set(queue)
    assert "File d'attente        : 0" in cli("stats")[1]


def test_offline_skips_known_and_ignored_names(cli: Cli, answers: list[str]) -> None:
    base = ("generate", "--formats", "3L", "--seed", "4")
    cli(*base, "--max-checks", "3")
    Path("non.txt").write_text("zzz", encoding="utf-8")
    out = cli(*base, "--no-check", "--max-generated", "0", "--ignore-file", "non.txt")[1]
    names = set(out.split())
    assert not names & {*answers, "zzz"} and len(names) == 26**3 - len({*answers, "zzz"})
    assert set(cli(*base, "--no-check", "--max-generated", "0", "--recheck")[1].split()) >= {
        *answers
    }


@pytest.mark.parametrize(
    "args",
    [
        ("--formats", "3L", "--no-check", "--max-checks", "3"),
        ("--formats", "3L", "--output", "x.txt"),
        ("--formats", "8C", "--no-check", "--max-generated", "0"),
        ("--no-check",),
        ("--output", "x.txt"),
    ],
)
def test_bad_offline_usage(cli: Cli, answers: list[str], args: tuple[str, ...]) -> None:
    assert cli("generate", *args)[0] == 1
    assert answers == [] and not Path("x.txt").exists()


def test_pause_is_announced_and_shown_in_stats(
    cli: Cli, db_path: str, answers: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def limited(*_: object) -> tuple[int, dict[str, str], bytes]:
        return 429, {"Retry-After": "2127"}, b""

    monkeypatch.setattr(unofficial_check, "_post", limited)
    code, out, _ = cli("generate", "--formats", "3L", "--max-checks", "1")
    assert code == 0 and "limites 1" in out
    assert "Pause en cours : reprise possible dans 35 min" in out
    assert "espacement actuel 60 s" in out
    out = cli("stats")[1]
    assert "Limites rencontrées   : 1" in out
    assert "Espacement actuel     : 60 s" in out
    assert "Reprise possible dans : 35 min" in out
    assert "Vérifiés (1 h / 24 h) : 1 / 1" in out


@pytest.mark.parametrize(
    ("seconds", "text"), [(0, "0 s"), (0.2, "1 s"), (61, "1 min 01 s"), (7260, "2 h 01 min")]
)
def test_duration(seconds: float, text: str) -> None:
    assert sniper._duration(seconds) == text


def test_countdown_shows_the_remaining_time(
    storage: UsernameStorage, clock: Clock, capsys: pytest.CaptureFixture[str]
) -> None:
    service = CheckService(storage, VerificationEngine(None, 1), Settings(), clock=clock)
    storage.extend_pause(clock() + 90)

    async def scenario() -> None:
        task = asyncio.create_task(sniper._countdown(service))
        await asyncio.sleep(0.05)
        task.cancel()

    asyncio.run(scenario())
    assert "Prochaine requête dans 1 min 30 s" in capsys.readouterr().out


def test_ctrl_c_stops_a_real_search(tmp_path: Path) -> None:
    """Vrai processus, attente réelle de 30 s interrompue : code 130, base intacte."""
    script = (
        "import sys; sys.path.insert(0, sys.argv[1])\n"
        "import sniper, unofficial_check\n"
        "unofficial_check._post = lambda *_: (200, {}, b'{\"taken\": false}')\n"
        "sys.exit(sniper.main(['--db', sys.argv[2], 'generate', '--formats', '4C']))\n"
    )
    (tmp_path / "config.toml").write_text("unofficial_check = true\n", encoding="utf-8")
    database = tmp_path / "s.db"
    windows = os.name == "nt"
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(ROOT), str(database)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
    )
    assert process.stdout is not None
    for line in process.stdout:
        if "AVAILABLE" in line:
            break
    time.sleep(0.5)
    started = time.monotonic()
    process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGINT)
    try:
        out, err = process.communicate(timeout=15)
    finally:
        process.kill()
    assert process.returncode == 130, (out, err)
    assert time.monotonic() - started < 10
    assert "Arrêt propre" in out and "vérifiés 1" in out
    conn = sqlite3.connect(database)
    assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    statuses = [r[0] for r in conn.execute("SELECT status FROM candidates ORDER BY id")]
    conn.close()
    assert statuses == ["AVAILABLE", "UNKNOWN"]
