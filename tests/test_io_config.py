"""Import, export et configuration."""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest

from config import Settings, load_settings
from errors import ConfigError, ExportError, ImportFileError
from exporters import new_file, render, write
from importers import NewCandidate, load_candidates
from models import Candidate, Status


def put(tmp_path: Path, name: str, content: str | bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return path


def test_txt(tmp_path: Path) -> None:
    path = put(tmp_path, "l.txt", "﻿nova\r\n# commentaire\n\n luna # note\n")
    assert [c.username for c in load_candidates(path)] == ["nova", "luna"]


@pytest.mark.parametrize("sep", [",", ";"])
def test_csv_with_header(tmp_path: Path, sep: str) -> None:
    rows = [["Username", "Category", "Priority"], ["nova", "court|rare", "80"], ["luna", "", ""]]
    path = put(tmp_path, "l.csv", "\n".join(sep.join(r) for r in rows))
    assert load_candidates(path) == [
        NewCandidate("nova", 80, ("court", "rare")),
        NewCandidate("luna"),
    ]


def test_csv_without_header(tmp_path: Path) -> None:
    path = put(tmp_path, "l.csv", "nova\nluna,ignoré\n")
    assert [c.username for c in load_candidates(path)] == ["nova", "luna"]
    assert load_candidates(put(tmp_path, "vide.csv", "\n")) == []


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("l.json", "[]"),
        ("l.txt", b"\xff\xfe\x00bad"),
        ("l.csv", "category,priority\nx,1\n"),
        ("l.csv", "username,priority\nnova,haute\n"),
        ("l.csv", "username,priority\nnova,101\n"),
    ],
)
def test_bad_files(tmp_path: Path, name: str, content: str | bytes) -> None:
    with pytest.raises(ImportFileError):
        load_candidates(put(tmp_path, name, content))


def test_missing_or_huge_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ImportFileError):
        load_candidates(tmp_path / "absent.txt")
    monkeypatch.setattr("importers.MAX_FILE_BYTES", 3)
    with pytest.raises(ImportFileError, match="volumineux"):
        load_candidates(put(tmp_path, "l.txt", "nova"))


CANDIDATE = Candidate(
    1, "nova", Status.ERROR, None, 80, 0.0, 60.0, 0, 1, "=cmd()", ("court", "rare")
)


def test_export_formats() -> None:
    row = next(csv.DictReader(io.StringIO(render([CANDIDATE], "csv"))))
    assert row["username"] == "nova" and row["categories"] == "court|rare"
    assert row["last_error"] == "'=cmd()"  # pas de formule dans un tableur
    data = json.loads(render([CANDIDATE], "json"))[0]
    assert data["last_checked_at"] == "1970-01-01T00:01:00+00:00"
    assert data["status"] == "ERROR" and data["confirmed_by"] is None
    assert render([CANDIDATE], "txt") == "nova\n"
    with pytest.raises(ExportError):
        render([], "xml")


def test_export_does_not_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "o.txt"
    write(path, "a", overwrite=False)
    with pytest.raises(ExportError):
        write(path, "b", overwrite=False)
    assert path.read_text() == "a"
    write(path, "b", overwrite=True)
    assert path.read_text() == "b"
    with pytest.raises(ExportError):
        write(tmp_path / "absent" / "o.txt", "a", overwrite=False)


def test_new_file_never_overwrites_a_file_created_meanwhile(tmp_path: Path) -> None:
    path = tmp_path / "o.txt"
    with pytest.raises(ExportError, match="existe déjà"), new_file(path) as file:
        file.write("moi")
        path.write_text("autre")
    assert path.read_text() == "autre"
    assert list(tmp_path.iterdir()) == [path]
    with pytest.raises(ExportError), new_file(tmp_path / "absent" / "o.txt"):
        pass


def test_config_defaults(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    assert load_settings() == Settings()


def test_example_config_matches_defaults() -> None:
    example = Path(__file__).resolve().parent.parent / "config.example.toml"
    assert load_settings(example) == Settings()


@pytest.mark.parametrize(
    "content",
    [
        'token = "x"',
        "db_path = 3",
        "monitor_interval_seconds = 1",
        "min_request_interval_seconds = 0",
        "monitor_interval_seconds = true",
        "request_timeout_seconds = nan",
        "confirmation_ttl_hours = -1",
        'log_level = "BAVARD"',
        'db_path = ""',
        "unofficial_check = 1",
        "search_max_checks = -1",
        "search_max_checks = 1.5",
        "search_max_generated = true",
        'search_formats = "3L"',
        "search_formats = [3]",
        'unofficial_check = "true"',
        "cassé",
    ],
)
def test_bad_config(tmp_path: Path, content: str) -> None:
    with pytest.raises(ConfigError):
        load_settings(put(tmp_path, "c.toml", content))


def test_explicit_config_must_exist(tmp_path: Path) -> None:
    with pytest.raises(ConfigError):
        load_settings(tmp_path / "absent.toml")
