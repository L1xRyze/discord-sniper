"""Moteur de vérification : statuts, réponses simulées, limites, sécurité."""

from __future__ import annotations

import ast
import asyncio
from pathlib import Path

import pytest
from conftest import Clock, FakeProvider, confirmed

import discord_api
from config import Settings
from errors import ProviderError, ProviderNetworkError, ProviderRateLimited
from importers import NewCandidate
from models import CheckResult, Confirmation, Status
from storage import UsernameStorage
from verification import AvailabilityProvider, CheckService, VerificationEngine

ROOT = Path(__file__).resolve().parent.parent
SOURCES = sorted(ROOT.glob("*.py"))
NETWORK_MODULES = {"requests", "aiohttp", "httpx", "urllib", "http", "socket", "websockets"}


def check(provider: AvailabilityProvider | None, name: str = "nova") -> CheckResult:
    return asyncio.run(VerificationEngine(provider, 0.2).check(name))


# --- Garanties de sécurité -------------------------------------------------


def test_only_the_unofficial_module_can_reach_the_network() -> None:
    assert len(SOURCES) > 10
    for path in SOURCES:
        if path.name == "unofficial_check.py":
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names: list[str] = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            for name in names:
                assert name.split(".")[0] not in NETWORK_MODULES, f"{path.name} : {name}"


def test_no_credential_handling_in_code() -> None:
    for path in SOURCES:
        text = path.read_text(encoding="utf-8").lower()
        assert "authorization" not in text, path.name
        assert "--token" not in text, path.name


def test_discord_offers_no_method_and_client_cannot_modify_account() -> None:
    assert discord_api.get_authorized_provider() is None
    assert not hasattr(discord_api, "DiscordAPIClient")
    assert not hasattr(discord_api, "check_username_available")


@pytest.mark.parametrize("status", [Status.AVAILABLE, Status.TAKEN])
def test_unconfirmed_fact_cannot_be_built(status: Status) -> None:
    with pytest.raises(ValueError):
        CheckResult(status, "x")


@pytest.mark.parametrize(
    "status", [Status.UNKNOWN, Status.ERROR, Status.INVALID, Status.RATE_LIMITED]
)
def test_uncertain_status_cannot_claim_confirmation(status: Status) -> None:
    with pytest.raises(ValueError):
        CheckResult(status, "x", confirmed_by=Confirmation.PROVIDER)


# --- Réponses simulées -----------------------------------------------------


def test_without_method_result_is_unknown() -> None:
    assert check(None).status is Status.UNKNOWN


def test_invalid_format_never_reaches_the_provider() -> None:
    provider = FakeProvider(lambda _: confirmed(Status.AVAILABLE))
    assert check(provider, "a b").status is Status.INVALID
    assert provider.calls == []


@pytest.mark.parametrize("status", [Status.AVAILABLE, Status.TAKEN])
def test_explicit_answer_is_accepted(status: Status) -> None:
    assert check(FakeProvider(lambda _: confirmed(status))).status is status


@pytest.mark.parametrize(
    ("outcome", "expected"),
    [
        (ProviderNetworkError("hors ligne"), Status.ERROR),
        (ConnectionResetError("coupé"), Status.ERROR),
        (TimeoutError(), Status.ERROR),
        (ProviderError("500"), Status.ERROR),
        (RuntimeError("bug"), Status.ERROR),
        (ProviderRateLimited(30), Status.RATE_LIMITED),
        (None, Status.ERROR),
        (True, Status.ERROR),
        ({"taken": False}, Status.ERROR),
        (CheckResult(Status.AVAILABLE, "x", confirmed_by=Confirmation.MANUAL), Status.ERROR),
        (CheckResult(Status.UNKNOWN, "x"), Status.UNKNOWN),
    ],
)
def test_outcomes(outcome: object, expected: Status) -> None:
    assert check(FakeProvider(lambda _: outcome)).status is expected


def test_slow_answer_is_an_error() -> None:
    class Slow(FakeProvider):
        async def check(self, username: str) -> CheckResult:
            await asyncio.sleep(5)
            return confirmed(Status.AVAILABLE)

    assert check(Slow(lambda _: None)).status is Status.ERROR


def test_provider_must_cite_documentation() -> None:
    provider = FakeProvider(lambda _: None)
    provider.documentation_url = ""
    with pytest.raises(ValueError):
        VerificationEngine(provider, 1)


@pytest.mark.parametrize("code", [100, 200, 204, 301, 400, 401, 403, 404, 409, 429, 500, 503])
def test_http_code_alone_proves_nothing(code: int) -> None:
    assert not discord_api.classify_http_status(code).needs_confirmation


def test_http_code_mapping() -> None:
    classify = discord_api.classify_http_status
    assert classify(429) is Status.RATE_LIMITED
    assert classify(403) is classify(500) is Status.ERROR
    assert classify(400) is classify(409) is Status.UNKNOWN


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Retry-After": "64.57"}, 64.57),
        ({"retry-after": "3"}, 3.0),
        ({"Retry-After": "bientôt"}, None),
        ({"Retry-After": "-5"}, None),
        ({"Retry-After": "nan"}, None),
        ({"Retry-After": "inf"}, None),
        ({}, None),
    ],
)
def test_retry_after(headers: dict[str, str], expected: float | None) -> None:
    assert discord_api.parse_retry_after(headers) == expected


# --- Limites et enregistrement ----------------------------------------------


def service(
    storage: UsernameStorage, provider: FakeProvider | None, clock: Clock
) -> CheckService:
    storage.add_candidates([NewCandidate("nova"), NewCandidate("luna")], source="t", at=clock())
    return CheckService(storage, VerificationEngine(provider, 1), Settings(), clock=clock)


def run(svc: CheckService, name: str = "nova") -> CheckResult:
    result = asyncio.run(svc.check(name))
    assert result is not None
    return result


def test_without_method_nothing_is_recorded(storage: UsernameStorage, clock: Clock) -> None:
    svc = service(storage, None, clock)
    storage.apply_result(
        "nova", CheckResult(Status.TAKEN, "manuel", confirmed_by=Confirmation.MANUAL), at=5
    )
    assert run(svc).status is Status.UNKNOWN
    assert storage.get("nova").status is Status.TAKEN
    assert storage.get("nova").last_checked_at == 5
    assert storage.get("luna").last_checked_at is None
    assert storage.get_meta_float("last_request_at") == 0


def test_rate_limit_is_respected_even_after_restart(db_path: str, clock: Clock) -> None:
    provider = FakeProvider(lambda _: ProviderRateLimited(100))
    with UsernameStorage(db_path) as store:
        assert run(service(store, provider, clock)).status is Status.RATE_LIMITED
    clock.now += 99
    with UsernameStorage(db_path) as store:
        result = run(service(store, provider, clock), "luna")
        assert result.status is Status.RATE_LIMITED
        assert store.get("luna").status is Status.UNKNOWN  # pas de requête, rien d'écrit
    assert provider.calls == ["nova"]
    clock.now += 2
    with UsernameStorage(db_path) as store:
        run(service(store, provider, clock), "luna")
    assert provider.calls == ["nova", "luna"]


@pytest.mark.parametrize("retry_after", [None, 0, -1, float("nan"), float("inf")])
def test_unusable_retry_after_uses_the_safe_default(
    storage: UsernameStorage, clock: Clock, retry_after: float | None
) -> None:
    svc = service(storage, FakeProvider(lambda _: ProviderRateLimited(retry_after)), clock)
    run(svc)
    assert svc.rate_limit_remaining() == Settings().default_retry_after_seconds


def test_errors_back_off_exponentially(storage: UsernameStorage, clock: Clock) -> None:
    svc = service(storage, FakeProvider(lambda _: ProviderNetworkError("x")), clock)
    delays = []
    for _ in range(12):
        run(svc)
        delays.append(storage.get("nova").next_check_at - clock())
        clock.now += 10_000
    assert delays[:4] == [60, 120, 240, 480]
    assert delays[-1] == Settings().error_backoff_max_seconds


def test_requests_are_spaced(
    storage: UsernameStorage, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = service(storage, FakeProvider(lambda _: confirmed(Status.TAKEN)), clock)
    pauses: list[float] = []

    async def fake_pause(seconds: float) -> bool:
        pauses.append(seconds)
        clock.now += seconds
        return False

    monkeypatch.setattr(svc, "pause", fake_pause)
    run(svc, "nova")
    run(svc, "luna")
    assert pauses == [0, 2]


def test_stop_before_request_sends_nothing(storage: UsernameStorage, clock: Clock) -> None:
    provider = FakeProvider(lambda _: confirmed(Status.TAKEN))
    svc = service(storage, provider, clock)
    svc.stop.set()
    assert asyncio.run(svc.check("nova")) is None
    assert provider.calls == []


def test_pause_can_be_interrupted(storage: UsernameStorage, clock: Clock) -> None:
    async def scenario() -> tuple[bool, bool]:
        svc = service(storage, None, clock)
        asyncio.get_running_loop().call_later(0.02, svc.stop.set)
        interrupted = await svc.pause(30)
        svc.stop.clear()
        return interrupted, await svc.pause(0.01)

    assert asyncio.run(scenario()) == (True, False)
