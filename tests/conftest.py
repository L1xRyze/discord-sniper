"""Fixtures communes. Tout accès réseau est bloqué pendant les tests."""

from __future__ import annotations

import socket
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from config import Settings
from models import CheckResult, Confirmation, Status
from storage import UsernameStorage


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    real_connect = socket.socket.connect

    def guard(self: socket.socket, address: object) -> object:
        # asyncio utilise une paire de sockets locales sous Windows.
        if isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1"):
            return real_connect(self, address)
        raise AssertionError(f"accès réseau interdit pendant les tests : {address}")

    def no_dns(*args: object, **_kwargs: object) -> object:
        raise AssertionError(f"résolution DNS interdite pendant les tests : {args}")

    monkeypatch.setattr(socket.socket, "connect", guard)
    monkeypatch.setattr(socket.socket, "connect_ex", guard)
    monkeypatch.setattr(socket, "getaddrinfo", no_dns)


@pytest.fixture
def db_path(tmp_path: Path) -> str:
    return str(tmp_path / "test.db")


@pytest.fixture
def storage(db_path: str) -> Iterator[UsernameStorage]:
    with UsernameStorage(db_path) as store:
        yield store


@pytest.fixture
def settings() -> Settings:
    return Settings()


class Clock:
    """Horloge contrôlée par le test."""

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


class FakeProvider:
    """Méthode simulée : aucun réseau, réponses choisies par le test."""

    name = "simulée"
    documentation_url = "https://example.invalid/doc"
    confirmation = Confirmation.PROVIDER

    def __init__(self, behaviour: Callable[[str], object]) -> None:
        self.behaviour = behaviour
        self.calls: list[str] = []

    async def check(self, username: str) -> CheckResult:
        self.calls.append(username)
        outcome = self.behaviour(username)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome  # type: ignore[return-value]


def confirmed(status: Status) -> CheckResult:
    return CheckResult(status, "simulée", "réponse explicite", Confirmation.PROVIDER)
