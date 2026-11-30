"""Vérification non officielle : réponses simulées, aucune requête réelle."""

from __future__ import annotations

import ast
import asyncio
import json
from collections.abc import Callable
from pathlib import Path

import pytest

import sniper
import unofficial_check
from errors import ProviderBlocked, ProviderError, ProviderRateLimited
from models import Confirmation, Status
from storage import UsernameStorage
from unofficial_check import UnofficialProvider, interpret
from verification import VerificationEngine

ROOT = Path(__file__).resolve().parent.parent
Response = tuple[int, dict[str, str], bytes]
Cli = Callable[..., tuple[int, str, str]]


def body(**data: object) -> bytes:
    return json.dumps(data).encode()


def refusal(*codes: object, field: str = "username") -> bytes:
    return body(code=50035, errors={field: {"_errors": [{"code": c} for c in codes]}})


# --- Lecture des réponses ---------------------------------------------------


@pytest.mark.parametrize(
    ("taken", "status"), [(True, Status.TAKEN), (False, Status.AVAILABLE)]
)
def test_explicit_answer_is_marked_unofficial(taken: bool, status: Status) -> None:
    result = interpret(200, {}, body(taken=taken))
    assert (result.status, result.confirmed_by) == (status, Confirmation.UNOFFICIAL)


@pytest.mark.parametrize(
    "content",
    [
        body(taken=None), body(taken=0), body(taken=1), body(taken="false"), body(taken=[]),
        body(), body(available=True), b"", b"null", b"[]", b"false", b"<html>", b"\xff",
        b'{"taken": false', b"[" * 60_000,
    ],
)  # fmt: skip
def test_ambiguous_success_stays_unknown(content: bytes) -> None:
    assert interpret(200, {}, content).status is Status.UNKNOWN


@pytest.mark.parametrize("code", sorted(unofficial_check.INVALID_CODES))
def test_known_format_refusal_is_invalid(code: str) -> None:
    assert interpret(400, {}, refusal(code)).status is Status.INVALID


@pytest.mark.parametrize(
    "content",
    [
        refusal("USERNAME_ALREADY_TAKEN"),
        refusal("USERNAME_INVALID_CHARACTERS", "AUTRE"),
        refusal("USERNAME_INVALID_CHARACTERS", field="captcha"),
        refusal(),
        refusal(None),
        body(errors={"username": "x"}),
        body(errors={"username": {"_errors": ["x"]}}),
        body(captcha_key=["captcha-required"]),
        body(taken=False),
        b"<html>",
    ],
)
def test_other_refusals_stay_unknown(content: bytes) -> None:
    assert interpret(400, {}, content).status is Status.UNKNOWN


@pytest.mark.parametrize("code", [401, 403, 404])
def test_refusal_blocks_further_requests(code: int) -> None:
    with pytest.raises(ProviderBlocked) as exc:
        interpret(code, {}, body(taken=False))
    assert exc.value.retry_after == unofficial_check.BLOCKED_PAUSE_SECONDS


@pytest.mark.parametrize("code", [201, 204, 301, 302, 409, 418, 500, 503])
def test_other_codes_prove_nothing(code: int) -> None:
    with pytest.raises(ProviderError):
        interpret(code, {}, body(taken=False))


@pytest.mark.parametrize(
    ("headers", "content", "expected"),
    [
        ({"Retry-After": "60"}, body(retry_after=12.5), 60),
        ({"Retry-After": "10"}, body(retry_after=1800), 1800),
        ({}, body(retry_after=True), None),
        ({}, b'{"retry_after": Infinity}', None),
        ({}, b'{"retry_after": -3}', None),
        ({}, b"<html>", None),
    ],
)
def test_longest_announced_wait_wins(
    headers: dict[str, str], content: bytes, expected: float | None
) -> None:
    with pytest.raises(ProviderRateLimited) as exc:
        interpret(429, headers, content)
    assert exc.value.retry_after == expected


# --- Requête ----------------------------------------------------------------


class FakeConnection:
    """Remplace HTTPSConnection et note ce qui serait envoyé."""

    sent: list[tuple[object, ...]]
    closed = 0
    status = 200

    def __init__(self, host: str, timeout: float, context: object) -> None:
        assert context is unofficial_check._tls_context()
        type(self).sent.append((host, timeout))

    def request(self, *args: object) -> None:
        type(self).sent.append(args)

    def getresponse(self) -> FakeConnection:
        return self

    def getheaders(self) -> list[tuple[str, str]]:
        return [("Content-Type", "application/json")]

    def read(self, limit: int) -> bytes:
        assert limit == unofficial_check.MAX_BODY_BYTES
        return body(taken=True)

    def close(self) -> None:
        type(self).closed += 1


def test_request_is_anonymous_and_unique(monkeypatch: pytest.MonkeyPatch) -> None:
    FakeConnection.sent, FakeConnection.closed = [], 0
    monkeypatch.setattr("http.client.HTTPSConnection", FakeConnection)
    result = asyncio.run(UnofficialProvider(5).check("nova"))
    assert result.status is Status.TAKEN
    assert FakeConnection.sent == [
        ("discord.com", 5),
        (
            "POST",
            "/api/v9/unique-username/username-attempt-unauthed",
            '{"username": "nova"}',
            unofficial_check.HEADERS,
        ),
    ]
    assert FakeConnection.closed == 1
    sent = {name.lower() for name in unofficial_check.HEADERS}
    assert sent == {"content-type", "accept", "user-agent"}
    assert "mozilla" not in unofficial_check.HEADERS["User-Agent"].lower()


@pytest.mark.parametrize("error", [ConnectionResetError("coupé"), TimeoutError()])
def test_network_failure_is_an_error(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    def fail(*_args: object) -> Response:
        raise error

    monkeypatch.setattr(unofficial_check, "_post", fail)
    result = asyncio.run(VerificationEngine(UnofficialProvider(1), 2).check("nova"))
    assert result.status is Status.ERROR


# --- Isolation ---------------------------------------------------------------


def test_only_check_and_search_use_the_method() -> None:
    users = [
        path.name
        for path in ROOT.glob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if (isinstance(node, ast.ImportFrom) and node.module == "unofficial_check")
        or (isinstance(node, ast.Import) and any(a.name == "unofficial_check" for a in node.names))
    ]
    assert users == ["sniper.py"]
    tree = ast.parse((ROOT / "sniper.py").read_text(encoding="utf-8"))

    def users_of(name: str) -> set[str]:
        return {
            f.name
            for f in tree.body
            if isinstance(f, ast.FunctionDef)
            and any(isinstance(n, ast.Name) and n.id == name for n in ast.walk(f))
        }

    assert users_of("UnofficialProvider") == {"_use_unofficial"}
    assert users_of("_use_unofficial") == {"cmd_check", "cmd_search"}


def test_method_cannot_claim_an_official_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    provider = UnofficialProvider(1)
    provider.confirmation = Confirmation.PROVIDER
    monkeypatch.setattr(unofficial_check, "_post", lambda *_: (200, {}, body(taken=False)))
    assert asyncio.run(VerificationEngine(provider, 1).check("nova")).status is Status.ERROR
    provider.confirmation = Confirmation.MANUAL
    with pytest.raises(ValueError):
        VerificationEngine(provider, 1)


# --- Ligne de commande --------------------------------------------------------


class Server:
    """Réponse simulée de Discord, avec le nombre d'appels."""

    def __init__(self) -> None:
        self.response: Response = (200, {}, body(taken=False))
        self.calls: list[str] = []

    def post(self, username: str, _timeout: float) -> Response:
        self.calls.append(username)
        return self.response


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch) -> Server:
    fake = Server()
    monkeypatch.setattr(unofficial_check, "_post", fake.post)
    return fake


@pytest.fixture
def cli(
    db_path: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> Cli:
    monkeypatch.chdir(tmp_path)

    def run(*args: str, enabled: bool = True) -> tuple[int, str, str]:
        flag = "true" if enabled else "false"
        Path("config.toml").write_text(f"unofficial_check = {flag}\n", encoding="utf-8")
        code = sniper.main(["--db", db_path, *args])
        captured = capsys.readouterr()
        return code, captured.out, captured.err

    return run


def test_disabled_by_default(cli: Cli, server: Server) -> None:
    assert cli("check", "nova", enabled=False)[0] == 3
    Path("config.toml").unlink()
    assert sniper.main(["--db", "x.db", "check", "nova"]) == 3
    assert server.calls == []


def test_check_records_the_origin(cli: Cli, server: Server) -> None:
    code, out, err = cli("check", "Nova")
    assert code == 0 and "AVAILABLE" in out and "sans garantie" in out
    assert "non officielle" in err
    assert server.calls == ["nova"]
    assert "confirmation non officielle" in cli("available")[1]
    assert "[non officielle]" in cli("history", "nova")[1]
    assert "non officielle" in cli("list")[1]
    assert '"unofficial"' in cli("export", "--format", "json")[1]
    assert "activé" in cli("stats")[1]


@pytest.mark.parametrize("args", [("nova", "luna"), ("--all",)])
def test_batches_are_refused(cli: Cli, server: Server, args: tuple[str, ...]) -> None:
    cli("add", "nova", "luna")
    code, _, err = cli("check", *args)
    assert code == 1 and "un seul pseudo" in err
    assert server.calls == []


def test_same_name_twice_is_one_request(cli: Cli, server: Server) -> None:
    assert cli("check", "nova", " NOVA ")[0] == 0
    assert server.calls == ["nova"]


def test_monitor_never_uses_it(cli: Cli, server: Server) -> None:
    cli("add", "nova")
    assert cli("monitor", "--once")[0] == 3
    assert server.calls == []


def test_invalid_format_sends_nothing(cli: Cli, server: Server) -> None:
    assert cli("check", "a..b")[0] == 1
    assert server.calls == []


def test_refused_name_is_invalid(cli: Cli, server: Server) -> None:
    server.response = (400, {}, refusal("USERNAME_INVALID_CHARACTERS"))
    code, out, _ = cli("check", "nova")
    assert code == 1 and "INVALID" in out


@pytest.mark.parametrize(
    ("response", "status", "minimum"),
    [
        ((429, {"Retry-After": "1800"}, b""), "RATE_LIMITED", 1700),
        ((429, {}, b""), "RATE_LIMITED", 200),
        ((403, {}, b"<html>"), "ERROR", 3500),
        ((404, {}, b""), "ERROR", 3500),
    ],
)
def test_stops_after_a_refusal(
    cli: Cli, server: Server, db_path: str, response: Response, status: str, minimum: float
) -> None:
    server.response = response
    code, out, _ = cli("check", "nova")
    assert code == 1 and status in out
    server.response = (200, {}, body(taken=False))
    code, out, _ = cli("check", "luna")  # nouvelle exécution : la pause est conservée
    assert code == 1 and "RATE_LIMITED" in out
    assert server.calls == ["nova"]
    with UsernameStorage(db_path) as store:
        until = store.get_meta_float("rate_limited_until")
        assert until - store.get_meta_float("last_request_at") > minimum
        assert store.get("luna").status is Status.UNKNOWN


def test_requests_are_spaced_even_with_a_lower_setting(
    cli: Cli, server: Server, monkeypatch: pytest.MonkeyPatch
) -> None:
    waits: list[float] = []

    async def pause(_service: object, seconds: float) -> bool:
        waits.append(seconds)
        return False

    monkeypatch.setattr("verification.CheckService.pause", pause)
    cli("check", "nova")
    cli("check", "luna")
    assert waits[0] == 0 and 25 < waits[1] <= 30
    assert server.calls == ["nova", "luna"]
