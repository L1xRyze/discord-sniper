"""Import de listes TXT et CSV."""

from __future__ import annotations

import csv
from dataclasses import dataclass
from pathlib import Path

from errors import ImportFileError

MAX_FILE_BYTES = 10 * 1024 * 1024
USERNAME_COLUMNS = ("username", "pseudo", "name")
KNOWN_COLUMNS = frozenset((*USERNAME_COLUMNS, "category", "categories", "priority"))


@dataclass(frozen=True, slots=True)
class NewCandidate:
    """Pseudo à ajouter. `priority=None` : priorité non précisée."""

    username: str
    priority: int | None = None
    categories: tuple[str, ...] = ()


def load_candidates(path: Path) -> list[NewCandidate]:
    """Lit un fichier .txt (un pseudo par ligne, # = commentaire) ou .csv."""
    suffix = path.suffix.lower()
    if suffix not in (".txt", ".csv"):
        raise ImportFileError(f"format non pris en charge : {path} (TXT ou CSV attendu)")
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            raise ImportFileError(f"fichier trop volumineux (max 10 Mo) : {path}")
        text = path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ImportFileError(f"fichier illisible : {path} ({exc})") from exc
    return _parse_csv(text, path) if suffix == ".csv" else _parse_txt(text)


def _parse_txt(text: str) -> list[NewCandidate]:
    lines = (line.partition("#")[0].strip() for line in text.splitlines())
    return [NewCandidate(line) for line in lines if line]


def _parse_csv(text: str, path: Path) -> list[NewCandidate]:
    first_line = text.partition("\n")[0]
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    try:
        rows = list(csv.reader(text.splitlines(), delimiter=delimiter))
    except csv.Error as exc:
        raise ImportFileError(f"CSV invalide : {path} ({exc})") from exc
    rows = [[cell.strip() for cell in row] for row in rows if any(c.strip() for c in row)]
    if not rows:
        return []

    header = [cell.lower() for cell in rows[0]]
    column = next((name for name in USERNAME_COLUMNS if name in header), None)
    if column is None:
        if KNOWN_COLUMNS & set(header):
            raise ImportFileError(f"colonne « username » absente de {path}")
        return [NewCandidate(row[0]) for row in rows if row[0]]

    result: list[NewCandidate] = []
    for number, row in enumerate(rows[1:], start=2):
        data = dict(zip(header, row, strict=False))
        username = data.get(column, "")
        if not username:
            continue
        raw = data.get("category") or data.get("categories") or ""
        categories = tuple(c.strip() for c in raw.split("|") if c.strip())
        result.append(
            NewCandidate(username, _priority(data.get("priority"), path, number), categories)
        )
    return result


def _priority(raw: str | None, path: Path, row: int) -> int | None:
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if not 0 <= value <= 100:
        raise ImportFileError(f"{path}, entrée {row} : priorité invalide {raw!r} (0-100)")
    return value
