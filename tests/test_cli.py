"""Toutes les commandes, de bout en bout, sur une base temporaire."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import pytest
from conftest import FakeProvider, confirmed

import sniper
from errors import ProviderRateLimited
from models import Status

ROOT = Path(__file__).resolve().parent.parent
COMMANDS = [
    "add", "remove", "list", "generate", "check", "record",
    "monitor", "history", "available", "export", "stats",
]  # fmt: skip

Cli = Callable[..., tuple[int, str, str]]


@pytest.fixture
def cli(
    db_path: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> Cli:
    monkeypatch.chdir(tmp_path)

    def run(*args: str, provider: FakeProvider | None = None) -> tuple[int, str, str]:
        code = sniper.main(["--db", db_path, *args], provider=provider)
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


@pytest.mark.parametrize("command", COMMANDS)
def test_help(command: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        sniper.main([command, "--help"])
    assert exc.value.code == 0
    assert command in capsys.readouterr().out


def test_token_is_refused() -> None:
    with pytest.raises(SystemExit) as exc:
        sniper.main(["--token", "x", "stats"])
    assert exc.value.code == 2


def test_add_list_remove(cli: Cli, tmp_path: Path) -> None:
    (tmp_path / "l.csv").write_text("username,priority\nluna,90\n", encoding="utf-8")
    code, out, _ = cli("add", "Nova", "nova", "x", "--file", "l.csv", "--category", "court")
    assert code == 0
    assert "2 ajouté(s), 0 rétabli(s), 1 doublon(s), 1 invalide(s)" in out
    _, out, _ = cli("list", "--category", "court")
    assert out.index("luna") < out.index("nova")
    assert "Aucun candidat" in cli("list", "--status", "taken")[1]
    assert "luna" not in cli("list", "--search", "nov")[1]

    code, out, err = cli("remove", "nova", "absent")
    assert code == 1 and "nova retiré" in out and "absent" in err
    assert "nova" not in cli("list")[1]
    assert "nova" in cli("history", "nova")[1]


def test_add_errors(cli: Cli) -> None:
    assert cli("add")[0] == 1
    assert cli("add", "x")[0] == 1
    assert cli("add", "--file", "absent.txt")[0] == 1
    assert "INVALID" in cli("add", "a b", "--keep-invalid")[1]


@pytest.mark.parametrize(
    "args",
    [
        ("combinations", "--prefix", "neo", "--separator", "_"),
        ("affixes", "--words", "fox", "--prefix", "its"),
        ("numbers", "--words", "fox"),
        ("leet", "--words", "sea"),
        ("repeats", "--words", "fox"),
        ("short", "--length", "4"),
        ("random", "--length", "5", "--no-digits"),
        ("patterns", "--pattern", "{word}{digit}", "x{vowel}"),
    ],
)
def test_generate_strategies(cli: Cli, args: tuple[str, ...]) -> None:
    code, out, _ = cli("generate", "--strategy", *args, "--count", "3", "--seed", "1")
    assert code == 0 and "non enregistré" in out
    assert "Aucun candidat" in cli("list")[1]


def test_generate_save_filters_and_ranking(cli: Cli) -> None:
    code, out, _ = cli(
        "generate", "--strategy", "random", "--length", "5", "--count", "10", "--seed", "1",
        "--no-digits", "--forbid-chars", "aeiou", "--save", "--category", "gen",
    )  # fmt: skip
    assert code == 0 and "10 ajouté(s)" in out
    lines = [line.split() for line in out.splitlines()[:10]]
    notes = [int(note) for note, _ in lines]
    assert notes == sorted(notes, reverse=True)
    assert not any(set("aeiou0123456789") & set(name) for _, name in lines)
    assert "gen" in cli("list")[1]


def test_generate_errors(cli: Cli) -> None:
    assert cli("generate", "--strategy", "patterns")[0] == 1
    assert cli("generate", "--strategy", "affixes")[0] == 1
    assert cli("generate", "--min-length", "9", "--max-length", "3")[0] == 1
    assert cli("generate", "--strategy", "random", "--length", "4", "--min-length", "9")[0] == 1
    with pytest.raises(SystemExit):
        cli("generate", "--count", "99999999")


def test_check_without_method_claims_nothing(cli: Cli) -> None:
    code, out, err = cli("check", "nova")
    assert code == 3
    assert "UNKNOWN" in out and "AVAILABLE" not in out
    assert "aucune méthode officielle" in err
    assert "Aucune disponibilité" in cli("available")[1]
    assert "jamais" in cli("list")[1]


def test_check_invalid_and_usage(cli: Cli) -> None:
    code, out, _ = cli("check", "a b")
    assert code == 1 and "INVALID" in out
    assert "Aucun candidat" in cli("list")[1]
    assert cli("check")[0] == 1
    assert cli("check", "nova", "--all")[0] == 1
    assert "Aucun candidat" in cli("check", "--all")[1]


def test_check_with_simulated_method(cli: Cli) -> None:
    provider = FakeProvider(lambda _: confirmed(Status.AVAILABLE))
    code, out, _ = cli("check", "nova", provider=provider)
    assert code == 0 and "AVAILABLE" in out
    assert "confirmation officielle" in cli("available")[1]


def test_check_all_stops_at_rate_limit(cli: Cli) -> None:
    cli("add", "nova", "luna", "mira")
    provider = FakeProvider(lambda _: ProviderRateLimited(60))
    code, out, _ = cli("check", "--all", provider=provider)
    assert code == 1 and out.count("RATE_LIMITED") == 1
    assert len(provider.calls) == 1


def test_record_available_and_stale(cli: Cli, monkeypatch: pytest.MonkeyPatch) -> None:
    assert cli("record", "nova", "available", "--note", "vu dans l'app")[0] == 0
    assert "confirmation manuelle" in cli("available")[1]
    cli("record", "luna", "taken")
    assert "luna" not in cli("available")[1]
    assert "vu dans l'app" in cli("history", "nova")[1]

    later = time.time() + 48 * 3600
    monkeypatch.setattr("storage.time.time", lambda: later)
    assert "nova" not in cli("available")[1]
    assert "PÉRIMÉE" in cli("available", "--include-stale")[1]
    cli("record", "nova", "unknown")
    assert "nova" not in cli("available", "--include-stale")[1]
    assert cli("record", "a b", "available")[0] == 1


def test_monitor_without_method(cli: Cli, tmp_path: Path) -> None:
    (tmp_path / "l.txt").write_text("nova", encoding="utf-8")
    code, out, err = cli("monitor", "--file", "l.txt")
    assert code == 3
    assert "1 ajouté(s)" in out and "0 vérifié(s)" in out and "manuellement" in out
    assert "aucune méthode officielle" in err
    assert cli("monitor", "--file", "absent.txt")[0] == 1


def test_monitor_once_with_simulated_method(cli: Cli) -> None:
    cli("add", "nova")
    provider = FakeProvider(lambda _: confirmed(Status.TAKEN))
    code, out, _ = cli("monitor", "--once", "--interval", "60", provider=provider)
    assert code == 0 and "TAKEN: 1" in out


def test_history_and_errors(cli: Cli) -> None:
    assert "Aucun historique" in cli("history")[1]
    assert "Aucune erreur" in cli("history", "--errors")[1]
    cli("check", "nova", provider=FakeProvider(lambda _: ConnectionError("hors ligne")))
    assert "hors ligne" in cli("history", "nova", "--errors")[1]
    assert "UNKNOWN -> ERROR" in cli("history", "nova")[1]


def test_export(cli: Cli, tmp_path: Path) -> None:
    cli("add", "nova")
    assert cli("export")[1].splitlines()[1].startswith("nova,UNKNOWN,")
    assert json.loads(cli("export", "--format", "json")[1])[0]["username"] == "nova"
    assert cli("export", "--output", "o.txt")[0] == 0
    assert (tmp_path / "o.txt").read_text(encoding="utf-8") == "nova\n"
    assert cli("export", "--output", "o.txt")[0] == 1
    assert cli("export", "--output", "o.txt", "--force")[0] == 0
    assert cli("export", "--output", "o.bin")[0] == 1


def test_stats(cli: Cli) -> None:
    cli("add", "nova")
    out = cli("stats")[1]
    assert "Candidats actifs      : 1" in out and "aucune méthode officielle" in out


def test_options_after_command_and_unexpected_error(
    cli: Cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = tmp_path / "other.db"
    assert cli("stats", "--db", str(other), "-v")[0] == 0
    assert other.exists()
    (tmp_path / "config.toml").write_text('token = "x"', encoding="utf-8")
    assert cli("stats")[0] == 1

    (tmp_path / "config.toml").write_text('log_file = "app.log"', encoding="utf-8")

    def crash(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("inattendu")

    monkeypatch.setattr("storage.UsernameStorage.stats", crash)
    assert cli("stats")[0] == 1
    assert "inattendu" in (tmp_path / "app.log").read_text(encoding="utf-8")


def test_signal_stops_a_real_process(tmp_path: Path) -> None:
    """Ctrl+C / Ctrl+Break sur un vrai processus : arrêt propre et code 130."""
    script = (
        "import sys; sys.path[:0] = [sys.argv[1], sys.argv[2]]\n"
        "import sniper\n"
        "from conftest import FakeProvider, confirmed\n"
        "from models import Status\n"
        "p = FakeProvider(lambda n: (print('PRET', flush=True), confirmed(Status.TAKEN))[1])\n"
        "sniper.main(['--db', sys.argv[3], 'add', 'nova'])\n"
        "sys.exit(sniper.main(['--db', sys.argv[3], 'monitor'], provider=p))\n"
    )
    windows = os.name == "nt"
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(ROOT), str(ROOT / "tests"), str(tmp_path / "s.db")],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=tmp_path,
        encoding="utf-8",
        creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if windows else 0,
    )
    assert process.stdout is not None
    for line in process.stdout:
        if "PRET" in line:
            break
    time.sleep(0.5)
    process.send_signal(signal.CTRL_BREAK_EVENT if windows else signal.SIGINT)
    try:
        out, err = process.communicate(timeout=15)
    finally:
        process.kill()
    assert process.returncode == 130, (out, err)
    assert "Arrêt propre" in out


def test_offline_format_generation_streams_to_file(cli: Cli, tmp_path: Path) -> None:
    target = tmp_path / "generated.txt"
    code, _out, err = cli(
        "generate", "--formats", "3L", "--no-check", "--max-generated", "1200",
        "--seed", "42", "--output", str(target),
    )
    names = target.read_text(encoding="utf-8").splitlines()
    assert code == 0
    assert len(names) == len(set(names)) == 1200
    assert "1200 pseudo(s)" in err and "aucune vérification" in err
    assert [p.name for p in tmp_path.iterdir() if "partiel" in p.name] == []

    code, _out, err = cli(
        "generate", "--formats", "3L", "--no-check", "--output", str(target)
    )
    assert code == 1 and "existe déjà" in err and "--force" not in err
    assert target.read_text(encoding="utf-8").splitlines() == names


@pytest.mark.parametrize("error", [KeyboardInterrupt(), RuntimeError("coupé")])
def test_interrupted_export_leaves_nothing_and_can_be_rerun(
    cli: Cli, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: BaseException
) -> None:
    target = tmp_path / "tous.txt"
    args = ("generate", "--formats", "4L", "--no-check", "--max-generated", "20000",
            "--output", str(target))  # fmt: skip
    real, calls = sniper.UsernameStorage.skipped_names, 0

    def fail(self: object, names: list[str], *, skip_checked: bool) -> set[str]:
        nonlocal calls
        calls += 1
        if calls == 25:  # des milliers de lignes sont déjà écrites
            raise error
        return real(self, names, skip_checked=skip_checked)  # type: ignore[arg-type]

    with monkeypatch.context() as patch:
        patch.setattr("storage.UsernameStorage.skipped_names", fail)
        assert cli(*args)[0] == (130 if isinstance(error, KeyboardInterrupt) else 1)
    assert calls == 25
    assert not target.exists()
    assert [p for p in tmp_path.iterdir() if "partiel" in p.name] == []
    assert cli(*args)[0] == 0
    assert len(target.read_text(encoding="utf-8").splitlines()) == 20_000
