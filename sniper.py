#!/usr/bin/env python3
"""Interface en ligne de commande.

Aucune commande ne se connecte à un compte Discord ni ne demande de token.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import itertools
import logging
import logging.handlers
import math
import signal
import sys
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import replace
from pathlib import Path

from config import Settings, load_settings
from discord_api import get_authorized_provider
from errors import CandidateNotFound, ConfigError, ExportError, GenerationError, SniperError
from exporters import FORMATS, iso, render, write
from importers import NewCandidate, load_candidates
from models import Candidate, CheckResult, Confirmation, Status
from monitor import Monitor
from search import CATEGORY, Search, SearchOptions, SearchReport
from storage import AddReport, UsernameStorage
from unofficial_check import MIN_INTERVAL_SECONDS, UnofficialProvider
from username_generator import (
    MAX_COUNT,
    Filters,
    NameFormat,
    Preferences,
    UsernameGenerator,
    rank,
)
from validation import ALLOWED_CHARS, MAX_LENGTH, MIN_LENGTH, normalize
from verification import AvailabilityProvider, CheckService, VerificationEngine

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_NO_METHOD = 3
EXIT_INTERRUPTED = 130
MAX_OFFLINE = 5_000_000
SAVE_BATCH = 5_000

NO_METHOD_MESSAGE = (
    "Aucune vérification effectuée : Discord ne documente aucune méthode officielle.\n"
    "Vérifiez vous-même dans l'application Discord, puis notez le résultat avec :\n"
    "  python sniper.py record PSEUDO available|taken"
)

Provider = AvailabilityProvider | None
Command = Callable[[argparse.Namespace, Settings, UsernameStorage, Provider], int]
logger = logging.getLogger("sniper")


# --- Types d'arguments -----------------------------------------------------


def _int_between(low: int, high: int) -> Callable[[str], int]:
    def parse(raw: str) -> int:
        try:
            value = int(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"nombre entier attendu : {raw!r}") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"valeur attendue entre {low} et {high}")
        return value

    return parse


def _status(raw: str) -> Status:
    try:
        return Status(raw.upper())
    except ValueError:
        names = ", ".join(Status)
        raise argparse.ArgumentTypeError(f"statut inconnu {raw!r} ({names})") from None


_positive = _int_between(1, 1_000_000)
_limit = _int_between(0, 1_000_000)
_priority = _int_between(0, 100)
_length = _int_between(MIN_LENGTH, MAX_LENGTH)


# --- Affichage --------------------------------------------------------------


_ORIGINS = {
    None: "-",
    Confirmation.MANUAL: "manuelle",
    Confirmation.PROVIDER: "officielle",
    Confirmation.UNOFFICIAL: "non officielle",
}


def _age(candidate: Candidate) -> str:
    return iso(candidate.last_checked_at) or "jamais"


def _print_candidates(candidates: Sequence[Candidate]) -> None:
    if not candidates:
        print("Aucun candidat.")
        return
    print(
        f"{'PSEUDO':<32}  {'STATUT':<12}  {'ORIGINE':<14}  PRIO"
        f"  {'VÉRIFIÉ (UTC)':<25}  CATÉGORIES"
    )
    for c in candidates:
        origin = _ORIGINS[c.confirmed_by]
        print(
            f"{c.username:<32}  {c.status:<12}  {origin:<14}  {c.priority:>4}"
            f"  {_age(c):<25}  {', '.join(c.categories) or '-'}"
        )


def _print_add_report(report: AddReport, *, kept_invalid: bool) -> None:
    print(
        f"{len(report.added)} ajouté(s), {len(report.restored)} rétabli(s),"
        f" {len(report.duplicates)} doublon(s), {len(report.invalid)} invalide(s)"
    )
    action = "conservé comme INVALID" if kept_invalid else "refusé"
    for name, reason in report.invalid.items():
        print(f"  {action} : {name!r} ({reason})")


def _print_result(username: str, result: CheckResult) -> None:
    detail = f" ({result.detail})" if result.detail else ""
    print(f"{username:<32}  {result.status}{detail}")


# --- Commandes --------------------------------------------------------------


def cmd_add(
    args: argparse.Namespace, _settings: Settings, storage: UsernameStorage, _p: Provider
) -> int:
    new = [NewCandidate(name) for name in args.usernames]
    for path in args.file:
        new.extend(load_candidates(path))
    if not new:
        raise SniperError("indiquez au moins un pseudo ou --file")
    new = [
        replace(
            c,
            priority=c.priority if args.priority is None else args.priority,
            categories=(*c.categories, *args.category),
        )
        for c in new
    ]
    report = storage.add_candidates(new, source="ajout", keep_invalid=args.keep_invalid)
    _print_add_report(report, kept_invalid=args.keep_invalid)
    accepted = report.added or report.restored or report.duplicates
    return EXIT_OK if accepted else EXIT_ERROR


def cmd_remove(
    args: argparse.Namespace, _settings: Settings, storage: UsernameStorage, _p: Provider
) -> int:
    code = EXIT_OK
    for name in args.usernames:
        try:
            storage.remove(name)
            print(f"{normalize(name)} retiré (historique conservé)")
        except CandidateNotFound as exc:
            print(f"Erreur : {exc}", file=sys.stderr)
            code = EXIT_ERROR
    return code


def cmd_list(
    args: argparse.Namespace, _settings: Settings, storage: UsernameStorage, _p: Provider
) -> int:
    _print_candidates(
        storage.list_candidates(
            status=args.status, category=args.category, search=args.search, limit=args.limit
        )
    )
    return EXIT_OK


def cmd_generate(
    args: argparse.Namespace, settings: Settings, storage: UsernameStorage, provider: Provider
) -> int:
    used = [d for d, default in args.search_defaults.items() if getattr(args, d) != default]
    if args.formats is not None:
        used = [d for d, default in args.strategy_defaults.items() if getattr(args, d) != default]
        if args.no_check:
            used = [d for d in used if d != "save"]
            if args.max_checks is not None:
                raise SniperError("--max-checks n'a pas de sens avec --no-check")
        elif args.output:
            raise SniperError("--output s'utilise avec --no-check")
    if used:
        names = ", ".join("--" + d.replace("_", "-") for d in used)
        relation = "incompatible avec" if args.formats is not None else "à utiliser avec"
        raise SniperError(f"{names} : {relation} --formats")
    if args.formats is not None:
        return cmd_search(args, settings, storage, provider)
    allowed =frozenset(args.allow_chars) if args.allow_chars else ALLOWED_CHARS
    forbidden = frozenset(args.forbid_chars)
    if args.no_digits:
        forbidden |= frozenset("0123456789")
    if args.no_separators:
        forbidden |= frozenset("._")
    generator = UsernameGenerator(
        seed=args.seed,
        filters=Filters(args.min_length, args.max_length, allowed, forbidden),
        words=args.words,
    )
    # On classe un échantillon plus large que le nombre demandé.
    pool = _generate(generator, args, min(MAX_COUNT, max(500, args.count * 10)))
    preferences = Preferences(tuple(args.prefer), args.prefer_start)
    best = rank(pool, preferences)[: args.count]
    if not best:
        raise GenerationError("aucun pseudo ne correspond à ces critères")
    for name, note in best:
        print(f"{note:>3}  {name}")
    if args.save:
        report = storage.add_candidates(
            [NewCandidate(name, note, tuple(args.category)) for name, note in best],
            source=f"génération:{args.strategy}",
            restore=False,
        )
        _print_add_report(report, kept_invalid=False)
    else:
        print(f"{len(best)} pseudo(s), non enregistré(s) (--save pour les ajouter)")
    return EXIT_OK


def _generate(generator: UsernameGenerator, args: argparse.Namespace, limit: int) -> list[str]:
    base = args.words or list(generator.NOUNS)
    match args.strategy:
        case "combinations":
            names = generator.generate_combinations(
                args.prefix, args.suffix, limit, args.separator or ("",)
            )
        case "affixes":
            if not (args.prefix or args.suffix):
                raise GenerationError("affixes demande --prefix et/ou --suffix")
            names = generator.generate_affixes(base, args.prefix or (), args.suffix or (), limit)
        case "numbers":
            names = generator.generate_with_numbers(base, max_count=limit)
        case "leet":
            names = generator.generate_leet_variations(base, limit)
        case "repeats":
            names = generator.generate_repeats(base, args.repeat, limit)
        case "short":
            names = generator.generate_short(args.length or 4, limit)
        case "random":
            names = generator.generate_random(args.length or 8, limit, not args.no_digits)
        case "patterns":
            names = generator.generate_patterns(args.pattern, limit)
        case other:
            raise GenerationError(f"stratégie inconnue : {other}")
    return list(names)


def _use_unofficial(settings: Settings) -> tuple[Settings, AvailabilityProvider]:
    """Méthode non officielle et sa cadence : seul endroit où elle est branchée."""
    interval = max(settings.min_request_interval_seconds, MIN_INTERVAL_SECONDS)
    return (
        replace(settings, min_request_interval_seconds=interval),
        UnofficialProvider(settings.request_timeout_seconds),
    )


def _duration(seconds: float) -> str:
    minutes, secs = divmod(math.ceil(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f"{hours} h {minutes:02d} min"
    return f"{minutes} min {secs:02d} s" if minutes else f"{secs} s"


def _clear_line() -> None:
    if sys.stdout.isatty():
        print("\r" + " " * 60 + "\r", end="")


async def _countdown(service: CheckService) -> None:
    """Temps restant avant la prochaine requête, sur une ligne mise à jour."""
    while True:
        remaining = service.next_request_in()
        if remaining >= 1:
            print(f"\rProchaine requête dans {_duration(remaining)}".ljust(60), end="", flush=True)
        await asyncio.sleep(1)


def _print_wait(seconds: float) -> None:
    _clear_line()
    at = time.strftime("%H:%M:%S", time.localtime(time.time() + seconds))
    print(f"Pause imposée : reprise dans {_duration(seconds)}, à {at}")


def _print_progress(name: str, result: CheckResult, report: SearchReport) -> None:
    _clear_line()
    counts = (
        f"générés {report.generated} | vérifiés {report.checked}"
        f" | disponibles {report.count(Status.AVAILABLE)} | pris {report.count(Status.TAKEN)}"
        f" | inconnus {report.count(Status.UNKNOWN)} | erreurs {report.count(Status.ERROR)}"
        f" | limites {report.limited}"
    )
    found = f" | derniers : {', '.join(report.found[-5:])}" if report.found else ""
    print(f"{name:<8}  {result.status:<9}  {counts}{found}")


def _generate_offline(
    args: argparse.Namespace,
    settings: Settings,
    storage: UsernameStorage,
    formats: tuple[NameFormat, ...],
    ignored: frozenset[str],
) -> int:
    """Génération massive, sans réseau : affichage, fichier ou file d'attente."""
    wanted = settings.search_max_generated if args.max_generated is None else args.max_generated
    space = sum(f.size for f in formats)
    if not wanted and space > MAX_OFFLINE:
        raise SniperError(f"{space} combinaisons : précisez --max-generated")
    skip_checked = settings.search_skip_checked and not args.recheck
    generator = UsernameGenerator(seed=args.seed)
    started = time.perf_counter()
    def usable_names():
        produced = 0
        for raw_batch in itertools.batched(generator.generate_formats(formats), 500):
            candidates = [n for n in raw_batch if n not in ignored]
            skipped = storage.skipped_names(candidates, skip_checked=skip_checked)
            for name in candidates:
                if name not in skipped:
                    yield name
                    produced += 1
                    if wanted and produced >= wanted:
                        return

    names = usable_names()
    count = 0
    added = 0
    output = None
    if args.output:
        # Écriture progressive : les gros exports ne résident plus en RAM.
        try:
            output = args.output.open("x", encoding="utf-8", newline="")
        except FileExistsError as exc:
            raise ExportError(f"{args.output} existe déjà (--force pour l'écraser)") from exc
        except OSError as exc:
            raise ExportError(f"écriture impossible : {args.output} ({exc})") from exc
    try:
        while batch := list(itertools.islice(names, SAVE_BATCH)):
            count += len(batch)
            if output is not None:
                output.writelines(f"{name}\n" for name in batch)
            elif not args.save:
                sys.stdout.writelines(f"{name}\n" for name in batch)
            if args.save:
                report = storage.add_candidates(
                    [NewCandidate(n, None, (CATEGORY, *args.category)) for n in batch],
                    source="génération hors ligne",
                    restore=False,
                )
                added += len(report.added)
    finally:
        if output is not None:
            output.close()
    elapsed = time.perf_counter() - started
    if args.save:
        print(f"{added} pseudo(s) ajouté(s) à la file d'attente", file=sys.stderr)
    print(
        f"{count} pseudo(s) sur {space} combinaisons en {elapsed:.2f} s"
        f" ({count / max(elapsed, 1e-9):.0f}/s), aucune vérification",
        file=sys.stderr,
    )
    return EXIT_OK


def cmd_search(
    args: argparse.Namespace, settings: Settings, storage: UsernameStorage, provider: Provider
) -> int:
    disabled = {NameFormat.parse(f) for f in settings.search_disabled_formats}
    if args.without_formats is not None:
        disabled = {NameFormat.parse(f) for f in args.without_formats}
    wanted = map(NameFormat.parse, args.formats or settings.search_formats)
    formats = tuple(dict.fromkeys(f for f in wanted if f not in disabled))
    if not formats:
        raise SniperError("tous les formats sélectionnés sont désactivés")
    ignored = frozenset(
        normalize(c.username) for path in args.ignore_file for c in load_candidates(path)
    )
    if args.no_check:
        return _generate_offline(args, settings, storage, formats, ignored)
    if provider is None and settings.unofficial_check:
        settings, provider = _use_unofficial(settings)
    if provider is None:
        print(
            "Recherche impossible : aucune méthode de vérification n'est activée.\n"
            "Pour la méthode non officielle, lisez le README puis mettez"
            " unofficial_check = true dans config.toml.",
            file=sys.stderr,
        )
        return EXIT_NO_METHOD

    def limit(value: int | None, default: int) -> int:
        return default if value is None else value

    options = SearchOptions(
        formats=formats,
        max_generated=limit(args.max_generated, settings.search_max_generated),
        max_checks=limit(args.max_checks, settings.search_max_checks),
        skip_checked=settings.search_skip_checked and not args.recheck,
        ignored=ignored,
        categories=tuple(args.category),
    )
    engine = _engine(settings, provider)
    interval = settings.min_request_interval_seconds
    print(f"File d'attente : {len(storage.pending(CATEGORY, time.time()))} pseudo(s)")
    print(
        f"Formats : {' '.join(map(str, formats))} | générations max :"
        f" {options.max_generated or 'sans limite'} | vérifications max :"
        f" {options.max_checks or 'sans limite'} | au plus une requête toutes les {interval:.0f} s"
    )
    if provider.confirmation is Confirmation.UNOFFICIAL:
        print("Vérification non officielle : un pseudo trouvé n'est ni réservé ni garanti.")
    print("Ctrl+C pour arrêter.")

    async def run(stop: asyncio.Event) -> tuple[SearchReport, float, float]:
        service = CheckService(storage, engine, settings, stop=stop)
        ticker = asyncio.create_task(_countdown(service)) if sys.stdout.isatty() else None
        search = Search(
            service,
            UsernameGenerator(seed=args.seed),
            options,
            on_result=_print_progress,
            on_wait=_print_wait,
        )
        try:
            report = await search.run()
        finally:
            if ticker is not None:
                ticker.cancel()
        return report, service.interval(), service.rate_limit_remaining()

    (report, interval, pause), stopped = _run_async(run)
    _clear_line()
    print(
        f"\nFin : {report.end_reason}.\n"
        f"Générés {report.generated}, ignorés {report.skipped}, vérifiés {report.checked},"
        f" disponibles {report.count(Status.AVAILABLE)}, pris {report.count(Status.TAKEN)},"
        f" inconnus {report.count(Status.UNKNOWN)}, invalides {report.count(Status.INVALID)},"
        f" erreurs {report.count(Status.ERROR)}, limites {report.limited}.\n"
        f"Durée {_duration(report.ended_at - report.started_at)},"
        f" {report.checked_per_hour:.0f} vérifications/h, générateur"
        f" {report.generated_per_second:.0f} pseudos/s, espacement actuel {interval:.0f} s."
    )
    if pause > 0:
        print(f"Pause en cours : reprise possible dans {_duration(pause)}.")
    if report.found:
        print(f"Trouvés : {', '.join(report.found)}")
        print("Non pris au moment du contrôle, sans garantie. Liste : sniper.py available")
    if stopped:
        print("Arrêt propre, résultats enregistrés.")
        return EXIT_INTERRUPTED
    return EXIT_ERROR if report.failed else EXIT_OK


def _engine(settings: Settings, provider: Provider) -> VerificationEngine:
    return VerificationEngine(provider, settings.request_timeout_seconds)


def cmd_check(
    args: argparse.Namespace, settings: Settings, storage: UsernameStorage, provider: Provider
) -> int:
    if bool(args.usernames) == args.all:
        raise SniperError("indiquez des pseudos, ou --all")
    if provider is None and settings.unofficial_check:
        if len(set(map(normalize, args.usernames))) != 1:
            raise SniperError("la vérification non officielle accepte un seul pseudo à la fois")
        settings, provider = _use_unofficial(settings)
        print(
            "Vérification non officielle, sans garantie (attente jusqu'à"
            f" {settings.min_request_interval_seconds:.0f} s).",
            file=sys.stderr,
        )
    engine = _engine(settings, provider)

    async def run(stop: asyncio.Event) -> list[tuple[str, CheckResult]]:
        service = CheckService(storage, engine, settings, stop=stop)
        results: list[tuple[str, CheckResult]] = []
        names = (
            [c.username for c in storage.list_candidates()]
            if args.all
            else list(dict.fromkeys(map(normalize, args.usernames)))
        )
        for name in names:
            result = engine.check_format(name)
            # Un pseudo invalide inconnu de la base est signalé sans être ajouté.
            if result is None or args.all:
                storage.add_candidates([NewCandidate(name)], source="vérification")
                result = await service.check(name)
            if result is None:
                break
            _print_result(name, result)
            results.append((name, result))
            if result.status is Status.RATE_LIMITED:
                break
        return results

    results, stopped = _run_async(run)
    if stopped:
        return EXIT_INTERRUPTED
    if not results:
        print("Aucun candidat.")
        return EXIT_OK
    if not engine.automatic and any(r.status is Status.UNKNOWN for _, r in results):
        print(NO_METHOD_MESSAGE, file=sys.stderr)
        return EXIT_NO_METHOD
    failed = any(r.status.is_failure or r.status is Status.INVALID for _, r in results)
    return EXIT_ERROR if failed else EXIT_OK


def cmd_record(
    args: argparse.Namespace, settings: Settings, storage: UsernameStorage, _p: Provider
) -> int:
    status = Status(args.result.upper())
    invalid = _engine(settings, None).check_format(args.username)
    if invalid is not None:
        raise SniperError(f"pseudo invalide : {invalid.detail}")
    storage.add_candidates([NewCandidate(args.username)], source="saisie manuelle")
    storage.apply_result(
        args.username,
        CheckResult(
            status,
            "manuel",
            args.note,
            Confirmation.MANUAL if status.needs_confirmation else None,
        ),
    )
    print(f"{normalize(args.username)} noté {status} (observation manuelle)")
    return EXIT_OK


def cmd_monitor(
    args: argparse.Namespace, settings: Settings, storage: UsernameStorage, provider: Provider
) -> int:
    if args.interval is not None:
        settings = replace(settings, monitor_interval_seconds=float(args.interval))
    engine = _engine(settings, provider)

    async def run(stop: asyncio.Event) -> int:
        monitor = Monitor(CheckService(storage, engine, settings, stop=stop), args.file)
        report = await monitor.run(once=args.once, force=args.force)
        if report.resumed_after_interruption:
            print("Reprise après une interruption.")
        print(f"{report.added} ajouté(s) depuis les listes, {report.checked} vérifié(s)")
        for status, count in sorted(report.by_status.items()):
            print(f"  {status}: {count}")
        for message in dict.fromkeys(report.list_errors):
            print(f"Erreur : {message}", file=sys.stderr)
        if report.stopped:
            print("Arrêt propre, progression enregistrée.")
            return EXIT_INTERRUPTED
        if report.list_errors:
            return EXIT_ERROR
        return EXIT_OK

    code, _ = _run_async(run)
    if code == EXIT_OK and not engine.automatic:
        waiting = storage.list_candidates(status=Status.UNKNOWN, limit=args.limit)
        if waiting:
            print("À vérifier manuellement, par priorité :")
            _print_candidates(waiting)
        print(NO_METHOD_MESSAGE, file=sys.stderr)
        return EXIT_NO_METHOD
    return code


def cmd_history(
    args: argparse.Namespace, _settings: Settings, storage: UsernameStorage, _p: Provider
) -> int:
    if args.errors:
        errors = storage.errors(args.username, args.limit)
        for e in errors:
            print(f"{iso(e.at)}  {e.username:<32}  {e.kind}  {e.message}")
        if not errors:
            print("Aucune erreur enregistrée.")
        return EXIT_OK
    entries = storage.history(args.username, args.limit)
    for h in entries:
        change = f"{h.old_status or 'nouveau'} -> {h.new_status}"
        detail = f" : {h.detail}" if h.detail else ""
        print(f"{iso(h.at)}  {h.username:<32}  {change:<28}  [{h.source}]{detail}")
    if not entries:
        print("Aucun historique.")
    return EXIT_OK


def cmd_available(
    args: argparse.Namespace, settings: Settings, storage: UsernameStorage, _p: Provider
) -> int:
    ttl = settings.confirmation_ttl_hours * 3600
    formats = [NameFormat.parse(f) for f in args.formats or ()]
    recent = storage.available(ttl_seconds=ttl)
    shown = (
        storage.available(ttl_seconds=ttl, include_stale=True) if args.include_stale else recent
    )
    if formats:
        shown = [c for c in shown if any(f.accepts(c.username) for f in formats)]
    if not shown:
        print("Aucune disponibilité confirmée.", file=sys.stderr if args.format else sys.stdout)
        return EXIT_OK
    if args.output or args.format:
        return _export(shown, args)
    recent_names = {c.username for c in recent}
    for c in shown:
        origin = _ORIGINS[c.confirmed_by]
        stale = "" if c.username in recent_names else "  PÉRIMÉE"
        print(f"{c.username:<32}  confirmation {origin} le {_age(c)}{stale}")
    print("Un pseudo peut être pris depuis sa confirmation.")
    return EXIT_OK


def cmd_export(
    args: argparse.Namespace, _settings: Settings, storage: UsernameStorage, _p: Provider
) -> int:
    return _export(storage.list_candidates(status=args.status, category=args.category), args)


def _export(candidates: Sequence[Candidate], args: argparse.Namespace) -> int:
    fmt = args.format
    if fmt is None:
        fmt = args.output.suffix.lower().lstrip(".") if args.output else "csv"
        if fmt not in FORMATS:
            raise ExportError(f"précisez --format ({', '.join(FORMATS)})")
    content = render(candidates, fmt)
    if args.output is None:
        sys.stdout.write(content)
    else:
        write(args.output, content, overwrite=args.force)
        print(f"{len(candidates)} candidat(s) exporté(s) dans {args.output}")
    return EXIT_OK


def cmd_stats(
    args: argparse.Namespace, settings: Settings, storage: UsernameStorage, provider: Provider
) -> int:
    stats = storage.stats()
    print(f"Candidats actifs      : {stats['total']}")
    for status in Status:
        print(f"  {status:<19} : {stats[status]}")
    print(f"Candidats retirés     : {stats['archived']}")
    print(f"Lignes d'historique   : {stats['history']}")
    print(f"Erreurs enregistrées  : {stats['errors']}")
    print(f"Surveillances lancées : {stats['runs']}")
    method = provider.name if provider else "aucune méthode officielle"
    print(f"Vérification auto     : {method}")
    unofficial = "désactivé"
    if settings.unofficial_check:
        unofficial = "activé (check, generate --formats)"
    print(f"Mode non officiel     : {unofficial}")
    if settings.unofficial_check:
        interval = max(settings.min_request_interval_seconds, MIN_INTERVAL_SECONDS)
        settings = replace(settings, min_request_interval_seconds=interval)
    service = CheckService(storage, _engine(settings, None), settings)
    activity = storage.activity(time.time())
    print(f"Vérifiés (1 h / 24 h) : {activity['hour']} / {activity['day']}")
    print(f"Limites rencontrées   : {activity['limits']}")
    print(f"File d'attente        : {len(storage.pending(CATEGORY, time.time()))}")
    print(f"Espacement actuel     : {service.interval():.0f} s")
    print(f"Reprise possible dans : {_duration(service.rate_limit_remaining())}")
    return EXIT_OK


# --- Arguments --------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    def add_common(target: argparse.ArgumentParser, *, top: bool) -> None:
        # Utilisables avant ou après la commande ; SUPPRESS évite que la valeur
        # par défaut de la sous-commande écrase celle donnée avant.
        default = None if top else argparse.SUPPRESS
        target.add_argument("--db", default=default, help="fichier SQLite")
        target.add_argument(
            "--config", type=Path, default=default, help="fichier TOML (défaut : config.toml)"
        )
        target.add_argument(
            "-v",
            "--verbose",
            action="store_true",
            default=False if top else argparse.SUPPRESS,
            help="journal détaillé",
        )

    parser = argparse.ArgumentParser(
        prog="sniper.py",
        description="Gestion de pseudos Discord candidats. Ne se connecte à aucun compte.",
        epilog=f"Codes de sortie : 0 succès, 1 erreur, 2 usage, {EXIT_NO_METHOD} aucune méthode"
        f" officielle, {EXIT_INTERRUPTED} interruption.",
        allow_abbrev=False,
    )
    add_common(parser, top=True)
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMANDE")

    def command(name: str, handler: Command, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text, allow_abbrev=False)
        add_common(sub, top=False)
        sub.set_defaults(handler=handler)
        return sub

    p = command("add", cmd_add, "ajouter des pseudos")
    p.add_argument("usernames", nargs="*", metavar="PSEUDO")
    p.add_argument("--file", type=Path, action="append", default=[], help="liste TXT ou CSV")
    p.add_argument("--category", action="append", default=[])
    p.add_argument("--priority", type=_priority, help="0-100 (défaut : 50)")
    p.add_argument("--keep-invalid", action="store_true", help="conserver avec le statut INVALID")

    p = command("remove", cmd_remove, "retirer des candidats (historique conservé)")
    p.add_argument("usernames", nargs="+", metavar="PSEUDO")

    p = command("list", cmd_list, "afficher les candidats")
    p.add_argument("--status", type=_status)
    p.add_argument("--category")
    p.add_argument("--search", help="texte contenu dans le pseudo")
    p.add_argument("--limit", type=_positive)

    p = command(
        "generate",
        cmd_generate,
        "générer et classer des pseudos, ou lancer une recherche automatique (--formats)",
    )
    p.add_argument(
        "--strategy",
        default="combinations",
        choices=[
            "combinations", "affixes", "numbers", "leet",
            "repeats", "short", "random", "patterns",
        ],
    )  # fmt: skip
    p.add_argument("--count", type=_int_between(1, MAX_COUNT), default=20)
    p.add_argument("--words", nargs="+", help="mots de base")
    p.add_argument("--prefix", nargs="+")
    p.add_argument("--suffix", nargs="+")
    p.add_argument("--separator", nargs="+", help="séparateurs (combinations)")
    p.add_argument("--pattern", nargs="+", default=[], help="ex. '{word}{digit}'")
    p.add_argument("--length", type=_length, help="longueur (short, random)")
    p.add_argument("--repeat", type=_int_between(2, 5), default=3, help="répétition maximale")
    p.add_argument("--min-length", type=_length, default=MIN_LENGTH)
    p.add_argument("--max-length", type=_length, default=MAX_LENGTH)
    p.add_argument("--allow-chars", help="seuls caractères autorisés")
    p.add_argument("--forbid-chars", default="", help="caractères interdits")
    p.add_argument("--no-digits", action="store_true")
    p.add_argument("--no-separators", action="store_true", help="ni point ni tiret bas")
    p.add_argument("--prefer", nargs="+", default=[], help="textes à privilégier")
    p.add_argument("--prefer-start", default="", help="début à privilégier")
    p.add_argument("--seed", type=int, help="résultat reproductible")
    p.add_argument("--save", action="store_true", help="enregistrer comme candidats")
    p.add_argument("--category", action="append", default=[])
    # Options qui n'ont de sens que dans l'un des deux modes.
    strategy_options = (
        "strategy", "count", "words", "prefix", "suffix", "separator", "pattern", "length",
        "repeat", "min_length", "max_length", "allow_chars", "forbid_chars", "no_digits",
        "no_separators", "prefer", "prefer_start", "save",
    )  # fmt: skip
    p.set_defaults(strategy_defaults={d: p.get_default(d) for d in strategy_options})
    g = p.add_argument_group(
        "recherche automatique", "génère, vérifie et enregistre ; limites : 0 = sans limite"
    )
    g.add_argument(
        "--formats",
        nargs="*",
        metavar="FORMAT",
        help="longueur + L (lettres) ou C (lettres et chiffres), ex. 3L 4C ;"
        " sans valeur : ceux de la configuration",
    )
    g.add_argument("--without-formats", nargs="+", metavar="FORMAT", help="formats à désactiver")
    g.add_argument("--max-generated", type=_limit, help="générations (défaut : configuration)")
    g.add_argument("--max-checks", type=_limit, help="vérifications (défaut : configuration)")
    g.add_argument("--recheck", action="store_true", help="revérifier les pseudos déjà tranchés")
    g.add_argument(
        "--ignore-file", type=Path, action="append", default=[], help="liste TXT/CSV à ignorer"
    )
    g.add_argument(
        "--no-check",
        action="store_true",
        help="générer sans rien vérifier ; --save ajoute à la file d'attente",
    )
    g.add_argument("--output", type=Path, help="fichier des pseudos (avec --no-check)")
    search_options = (
        "without_formats", "max_generated", "max_checks", "recheck", "ignore_file",
        "no_check", "output",
    )  # fmt: skip
    p.set_defaults(search_defaults={d: p.get_default(d) for d in search_options})

    p = command("check", cmd_check, "vérifier des candidats si une méthode autorisée existe")
    p.add_argument("usernames", nargs="*", metavar="PSEUDO")
    p.add_argument("--all", action="store_true", help="tous les candidats")

    p = command("record", cmd_record, "noter une vérification faite soi-même dans Discord")
    p.add_argument("username", metavar="PSEUDO")
    p.add_argument("result", choices=["available", "taken", "unknown"])
    p.add_argument("--note", default="")

    p = command("monitor", cmd_monitor, "surveiller les candidats")
    p.add_argument("--file", type=Path, action="append", default=[], help="liste à suivre")
    p.add_argument("--interval", type=_int_between(60, 604_800), help="secondes (min. 60)")
    p.add_argument("--once", action="store_true", help="un seul passage")
    p.add_argument("--force", action="store_true", help="remplacer une surveillance active")
    p.add_argument("--limit", type=_positive, default=20, help="taille de la file manuelle")

    p = command("history", cmd_history, "consulter l'historique")
    p.add_argument("username", nargs="?", metavar="PSEUDO")
    p.add_argument("--errors", action="store_true", help="afficher les erreurs")
    p.add_argument("--limit", type=_positive, default=50)

    p = command("available", cmd_available, "afficher les disponibilités confirmées")
    p.add_argument("--include-stale", action="store_true", help="inclure les périmées")
    p.add_argument("--formats", nargs="+", metavar="FORMAT", help="ex. 3L 4C")
    p.add_argument("--output", type=Path, help="exporter dans ce fichier")
    p.add_argument("--format", choices=FORMATS, help="format d'export")
    p.add_argument("--force", action="store_true", help="écraser le fichier")

    p = command("export", cmd_export, "exporter les candidats")
    p.add_argument("--output", type=Path, help="fichier (défaut : sortie standard)")
    p.add_argument("--format", choices=FORMATS)
    p.add_argument("--status", type=_status)
    p.add_argument("--category")
    p.add_argument("--force", action="store_true", help="écraser le fichier")

    command("stats", cmd_stats, "afficher les statistiques")
    return parser


# --- Exécution --------------------------------------------------------------


def _run_async[T](
    main_coroutine: Callable[[asyncio.Event], Coroutine[object, object, T]],
) -> tuple[T, bool]:
    """Exécute une tâche ; Ctrl+C et SIGTERM demandent un arrêt propre."""

    async def runner() -> tuple[T, bool]:
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()

        def request_stop(*_args: object) -> None:
            loop.call_soon_threadsafe(stop.set)

        names = ("SIGINT", "SIGTERM", "SIGBREAK")
        signals = [getattr(signal, n) for n in names if hasattr(signal, n)]
        previous = {s: signal.signal(s, request_stop) for s in signals}
        try:
            return await main_coroutine(stop), stop.is_set()
        finally:
            for s, handler in previous.items():
                signal.signal(s, handler)

    return asyncio.run(runner())


def _setup_logging(settings: Settings, verbose: bool) -> None:
    handler: logging.Handler = logging.StreamHandler()
    if settings.log_file:
        try:
            handler = logging.handlers.RotatingFileHandler(
                settings.log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
            )
        except OSError as exc:
            raise ConfigError(f"journal inaccessible : {exc}") from exc
    handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s"))
    root = logging.getLogger()
    for old in root.handlers[:]:
        if getattr(old, "_sniper", False):
            root.removeHandler(old)
            old.close()
    handler._sniper = True  # type: ignore[attr-defined]
    root.addHandler(handler)
    root.setLevel(logging.INFO if verbose else settings.log_level)


def main(argv: Sequence[str] | None = None, provider: Provider = None) -> int:
    """Point d'entrée. `provider` sert aux tests ; par défaut, la méthode officielle."""
    for stream in (sys.stdout, sys.stderr):
        # La console Windows n'est pas toujours en UTF-8.
        if isinstance(stream, io.TextIOWrapper):
            stream.reconfigure(encoding="utf-8", errors="replace", line_buffering=True)
    args = build_parser().parse_args(argv)
    try:
        settings = load_settings(args.config)
        if args.db:
            settings = replace(settings, db_path=args.db)
        _setup_logging(settings, args.verbose)
        method = provider if provider is not None else get_authorized_provider()
        with UsernameStorage(settings.db_path) as storage:
            handler: Command = args.handler
            return handler(args, settings, storage, method)
    except SniperError as exc:
        print(f"Erreur : {exc}", file=sys.stderr)
        return EXIT_ERROR
    except KeyboardInterrupt:
        print("Interrompu.", file=sys.stderr)
        return EXIT_INTERRUPTED
    except Exception:
        logger.exception("Erreur inattendue")
        return EXIT_ERROR


if __name__ == "__main__":
    sys.exit(main())
