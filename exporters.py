"""Export des candidats en CSV, JSON ou TXT."""

from __future__ import annotations

import csv
import io
import json
import os
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import IO

from errors import ExportError
from models import Candidate

FORMATS = ("csv", "json", "txt")
COLUMNS = (
    "username",
    "status",
    "confirmed_by",
    "priority",
    "categories",
    "added_at",
    "last_checked_at",
    "last_error",
)


def iso(timestamp: float | None) -> str | None:
    """Date ISO 8601 en UTC."""
    if timestamp is None:
        return None
    return datetime.fromtimestamp(timestamp, UTC).isoformat(timespec="seconds")


def _row(candidate: Candidate) -> dict[str, object]:
    return {
        "username": candidate.username,
        "status": candidate.status.value,
        "confirmed_by": candidate.confirmed_by.value if candidate.confirmed_by else None,
        "priority": candidate.priority,
        "categories": list(candidate.categories),
        "added_at": iso(candidate.added_at),
        "last_checked_at": iso(candidate.last_checked_at),
        "last_error": candidate.last_error,
    }


def _safe_cell(value: object) -> object:
    """Empêche un tableur d'interpréter une cellule comme une formule."""
    if isinstance(value, list):
        value = "|".join(value)
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def render(candidates: Sequence[Candidate], fmt: str) -> str:
    rows = [_row(c) for c in candidates]
    if fmt == "json":
        return json.dumps(rows, ensure_ascii=False, indent=2) + "\n"
    if fmt == "txt":
        return "".join(f"{c.username}\n" for c in candidates)
    if fmt == "csv":
        buffer = io.StringIO()
        writer = csv.DictWriter(buffer, COLUMNS, lineterminator="\n")
        writer.writeheader()
        for row in rows:
            writer.writerow({k: _safe_cell(v) for k, v in row.items()})
        return buffer.getvalue()
    raise ExportError(f"format inconnu : {fmt}")


def write(path: Path, content: str, *, overwrite: bool) -> None:
    """Écrit le fichier ; refuse d'écraser sans accord explicite."""
    try:
        with path.open("w" if overwrite else "x", encoding="utf-8", newline="") as file:
            file.write(content)
    except FileExistsError as exc:
        raise ExportError(f"{path} existe déjà (--force pour l'écraser)") from exc
    except OSError as exc:
        raise ExportError(f"écriture impossible : {path} ({exc})") from exc


@contextmanager
def new_file(path: Path) -> Iterator[IO[str]]:
    """Fichier écrit progressivement, qui n'apparaît qu'une fois complet.

    En cas d'erreur ou d'interruption, rien ne reste ; un fichier existant n'est
    jamais écrasé.
    """
    if path.exists():
        raise ExportError(f"{path} existe déjà")
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", newline="", dir=path.parent,
            prefix=f".{path.name}.", suffix=".partiel", delete=False,
        ) as file:  # fmt: skip
            temporary = Path(file.name)
            yield file
        path.open("x").close()  # réserve le nom : échoue s'il a été créé entre-temps
        os.replace(temporary, path)
        temporary = None
    except FileExistsError as exc:
        raise ExportError(f"{path} existe déjà") from exc
    except OSError as exc:
        raise ExportError(f"écriture impossible : {path} ({exc})") from exc
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
