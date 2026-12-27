"""A dependency outage is a 503 with the API's JSON body, and health reports each dependency (gm-catalog-api-j33m).

Before: with Neo4j down, graph routes answered ``500 text/plain``; with Valkey down, ``/api/auth/me`` did,
while sign-in still handed out a token no request would accept; and both health endpoints said
``healthy``. Everything here runs against fakes: nothing connects to PostgreSQL, Neo4j or Valkey.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import psycopg
import pytest
from common import HealthServer
from common.db_resilience import CircuitOpenError, ConnectionEstablishmentError
from fastapi.testclient import TestClient
from neo4j.exceptions import ServiceUnavailable, SessionExpired
from valkey.exceptions import ConnectionError as ValkeyConnectionError
from valkey.exceptions import TimeoutError as ValkeyTimeoutError

import api.api as api_module
import api.routers.auth as auth_router
from api.auth import _hash_password
from api.dependency_errors import DEPENDENCY_UNAVAILABLE_DETAIL, unavailable_dependency
from api.dependency_health import (
    DEGRADED,
    DOWN,
    HEALTHY,
    NOT_CONFIGURED,
    UNHEALTHY,
    UP,
    DependencyHealth,
    build_dependency_health,
    overall_status,
)
from api.limiter import limiter
from api.valkey_routing import RoutedValkey
from tests.conftest import TEST_USER_EMAIL, make_sample_user_row


# Text a real driver error carries: a host, a port and a credential-shaped string. None of it may reach the client.
LEAKY = "Couldn't connect to neo4j-internal:7687 as neo4j/s3cret (resolved to 10.9.8.7)"


def _outage_503_problems(response: Any) -> list[str]:
    """What is wrong with ``response`` as an outage 503 (empty when it is right)."""
    problems = []
    if response.status_code != 503:
        problems.append(f"status {response.status_code}")
    if not response.headers.get("content-type", "").startswith("application/json"):
        problems.append(f"content-type {response.headers.get('content-type')}")
    elif response.json() != {"detail": DEPENDENCY_UNAVAILABLE_DETAIL}:
        problems.append(f"body {response.text}")
    if response.headers.get("retry-after") != "30":
        problems.append(f"retry-after {response.headers.get('retry-after')}")
    problems.extend(f"leaks {fragment!r}" for fragment in ("neo4j-internal", "7687", "s3cret", "10.9.8.7", "Traceback") if fragment in response.text)
    return problems


# --- Neo4j ------------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ServiceUnavailable(LEAKY),
        SessionExpired(LEAKY),
        ConnectionEstablishmentError(f"AsyncNeo4j: Failed to establish connection after 5 attempts ({LEAKY})"),
        CircuitOpenError("AsyncNeo4j: Circuit breaker is OPEN"),
    ],
    ids=["service-unavailable", "session-expired", "reconnect-failed", "circuit-open"],
)
@pytest.mark.parametrize(
    ("path", "needs_auth"),
    [("/api/explore?name=Kraftwerk&type=artist", False), ("/api/graph/stats", False), ("/api/user/collection", True)],
    ids=["explore", "graph-stats", "user-collection"],
)
def test_neo4j_outage_is_a_503_on_the_graph_routes(
    test_client: TestClient,
    mock_neo4j: MagicMock,
    auth_headers: dict[str, str],
    error: Exception,
    path: str,
    needs_auth: bool,
) -> None:
    mock_neo4j.session.side_effect = error
    response = test_client.get(path, headers=auth_headers if needs_auth else {})
    assert _outage_503_problems(response) == []


# --- Valkey -----------------------------------------------------------------------------------------------


@pytest.mark.parametrize("error", [ValkeyConnectionError(LEAKY), ValkeyTimeoutError(LEAKY)], ids=["connection", "timeout"])
def test_valkey_outage_is_a_503_on_auth_me(test_client: TestClient, mock_valkey: AsyncMock, auth_headers: dict[str, str], error: Exception) -> None:
    mock_valkey.get.side_effect = error
    assert _outage_503_problems(test_client.get("/api/auth/me", headers=auth_headers)) == []


def _login(client: TestClient, password: str) -> Any:
    limiter._storage.reset()
    return client.post("/api/auth/login", json={"email": TEST_USER_EMAIL, "password": password})


def test_login_with_valkey_down_is_a_503_and_issues_no_token(test_client: TestClient, mock_cur: AsyncMock, mock_valkey: AsyncMock) -> None:
    """Every Valkey command fails: the token could never pass the revocation check, so none is handed out."""
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    for name in ("eval", "delete", "get"):
        setattr(mock_valkey, name, AsyncMock(side_effect=ValkeyConnectionError(LEAKY)))

    response = _login(test_client, "right-password-1")

    assert response.status_code == 503
    assert response.headers["retry-after"] == "30"
    body = response.json()
    assert "access_token" not in body
    assert body == {"detail": auth_router._LOGIN_UNAVAILABLE_DETAIL}
    assert "neo4j-internal" not in response.text


def test_login_with_valkey_up_still_issues_a_token_that_auth_me_accepts(test_client: TestClient, mock_cur: AsyncMock) -> None:
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    response = _login(test_client, "right-password-1")
    assert response.status_code == 200
    token = response.json()["access_token"]
    me = test_client.get("/api/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code != 401


def test_login_refuses_a_token_revoked_while_signing_in(test_client: TestClient, mock_cur: AsyncMock, mock_valkey: AsyncMock) -> None:
    """A password change committed during sign-in revokes the new token; sign-in says so instead of returning it.

    The answer asks for a fresh sign-in rather than claiming the password was wrong: the password sent may
    be the new one (gm-catalog-api-l620). The retry gets a token for the new password and a 401 for the old.
    """
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))

    async def get(key: str) -> str | None:
        return str(2**40) if "password_changed:" in key else None

    mock_valkey.get = AsyncMock(side_effect=get)
    response = _login(test_client, "right-password-1")
    assert response.status_code == 503
    assert response.headers["retry-after"] == "1"
    assert response.json() == {"detail": auth_router._SIGN_IN_RACED_DETAIL}
    assert "access_token" not in response.json()


# --- PostgreSQL -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ConnectionEstablishmentError("Failed to get PostgreSQL connection after 5 attempts"),
        CircuitOpenError("AsyncPostgreSQL: Circuit breaker is OPEN"),
        psycopg.OperationalError(f"consuming input failed: server closed the connection unexpectedly ({LEAKY})"),
    ],
    ids=["pool-exhausted-retries", "circuit-open", "connection-lost"],
)
def test_postgres_outage_is_a_503(test_client: TestClient, mock_pool: MagicMock, auth_headers: dict[str, str], error: Exception) -> None:
    mock_pool.connection.side_effect = error
    assert _outage_503_problems(test_client.get("/api/auth/me", headers=auth_headers)) == []


def test_a_statement_error_is_not_mistaken_for_an_outage() -> None:
    """Only unreachability maps to 503; a cancelled statement or a bad query is still a 500 (a bug, not an outage)."""
    assert unavailable_dependency(psycopg.errors.QueryCanceled("canceling statement due to statement timeout")) is None
    assert unavailable_dependency(psycopg.errors.SyntaxError("syntax error")) is None
    assert unavailable_dependency(psycopg.errors.AdminShutdown("terminating connection due to administrator command")) == "postgres"
    assert unavailable_dependency(ValueError("nope")) is None


def test_an_unrelated_error_stays_a_500(test_client: TestClient, mock_neo4j: MagicMock) -> None:
    mock_neo4j.session.side_effect = RuntimeError("a real bug")
    assert test_client.get("/api/graph/stats").status_code == 500


# --- DependencyHealth -------------------------------------------------------------------------------------


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _probe(result: BaseException | None = None) -> AsyncMock:
    return AsyncMock(side_effect=result) if result is not None else AsyncMock(return_value=None)


@pytest.mark.asyncio
async def test_each_dependency_is_reported() -> None:
    checker = DependencyHealth(
        {"postgres": _probe(), "neo4j": _probe(ServiceUnavailable(LEAKY)), "valkey": _probe(), "extra": None},
    )
    readings = await checker.refresh()
    assert readings["postgres"].status == UP
    assert readings["valkey"].status == UP
    assert readings["neo4j"].status == DOWN
    assert readings["neo4j"].error == "ServiceUnavailable"  # the type, never the message
    assert readings["extra"].status == NOT_CONFIGURED
    assert "neo4j-internal" not in json.dumps({name: reading.as_dict() for name, reading in readings.items()})


@pytest.mark.asyncio
async def test_a_hung_dependency_is_bounded_by_the_timeout() -> None:
    async def hang() -> None:
        await asyncio.sleep(60)

    checker = DependencyHealth({"postgres": _probe(), "valkey": hang}, timeout=0.05)
    readings = await asyncio.wait_for(checker.refresh(), timeout=2)
    assert readings["valkey"].status == DOWN
    assert readings["valkey"].error == "timeout"


@pytest.mark.asyncio
async def test_readings_are_cached_so_health_cannot_hammer_a_dependency() -> None:
    clock = Clock()
    probe = _probe()
    checker = DependencyHealth({"neo4j": probe}, cache_seconds=5, clock=clock)
    for _ in range(10):
        await checker.refresh()
    assert probe.await_count == 1
    clock.now += 5
    await checker.refresh()
    assert probe.await_count == 2


@pytest.mark.asyncio
async def test_concurrent_health_checks_share_one_round_of_probes() -> None:
    gate = asyncio.Event()
    calls = 0

    async def slow() -> None:
        nonlocal calls
        calls += 1
        await gate.wait()

    checker = DependencyHealth({"valkey": slow})
    waiters = [asyncio.create_task(checker.refresh()) for _ in range(20)]
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*waiters)
    assert calls == 1


@pytest.mark.parametrize(
    ("down", "expected"),
    [((), HEALTHY), (("neo4j",), DEGRADED), (("valkey",), DEGRADED), (("neo4j", "valkey"), DEGRADED), (("postgres",), UNHEALTHY)],
)
@pytest.mark.asyncio
async def test_overall_status(down: tuple[str, ...], expected: str) -> None:
    checker = DependencyHealth({name: _probe(ConnectionError()) if name in down else _probe() for name in ("postgres", "neo4j", "valkey")})
    readings = await checker.refresh()
    assert overall_status(readings) == expected


def test_a_separate_cache_valkey_is_reported_on_its_own() -> None:
    checker = build_dependency_health(MagicMock(), RoutedValkey(AsyncMock(), AsyncMock()), None)
    readings = asyncio.run(checker.refresh())
    assert set(readings) == {"postgres", "neo4j", "valkey", "valkey_cache"}
    assert readings["neo4j"].status == NOT_CONFIGURED


# --- /health and :8005/health -----------------------------------------------------------------------------


@pytest.fixture
def checker_with(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    def install(*down: str) -> DependencyHealth:
        checker = DependencyHealth({name: _probe(ConnectionError()) if name in down else _probe() for name in ("postgres", "neo4j", "valkey")})
        monkeypatch.setattr(api_module, "_dependency_health", checker)
        return checker

    yield install


@pytest.mark.parametrize(
    ("down", "status", "code"),
    [((), "healthy", 200), (("neo4j",), "degraded", 200), (("valkey",), "degraded", 200), (("postgres",), "unhealthy", 503)],
)
def test_app_health_reports_each_dependency(test_client: TestClient, checker_with: Any, down: tuple[str, ...], status: str, code: int) -> None:
    checker_with(*down)
    response = test_client.get("/health")
    assert response.status_code == code
    body = response.json()
    assert body["status"] == status
    assert set(body["dependencies"]) == {"postgres", "neo4j", "valkey"}
    for name in ("postgres", "neo4j", "valkey"):
        assert body["dependencies"][name]["status"] == (DOWN if name in down else UP)


@pytest.fixture
def service_loop(monkeypatch: pytest.MonkeyPatch) -> Iterator[asyncio.AbstractEventLoop]:
    """The service's event loop, running in its own thread as uvicorn's does, so health is probed from another thread."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(api_module, "_loop", loop)
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(timeout=5)
    loop.close()


@pytest.mark.parametrize(
    ("down", "status", "code"),
    [((), "healthy", 200), (("neo4j",), "degraded", 200), (("valkey",), "degraded", 200), (("postgres",), "unhealthy", 503)],
)
def test_dedicated_health_port_reports_each_dependency(
    test_client: TestClient,  # noqa: ARG001  # sets the module's pool, so the service is past "starting"
    checker_with: Any,
    service_loop: asyncio.AbstractEventLoop,  # noqa: ARG001
    down: tuple[str, ...],
    status: str,
    code: int,
) -> None:
    checker_with(*down)
    server = HealthServer(0, api_module.get_health_data)
    server.RequestHandlerClass = api_module._ApiHealthHandler
    server.start_background()
    try:
        port = server.server_address[1]
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=5) as reply:  # nosec B310
                got_code, body = reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as error:
            got_code, body = error.code, json.loads(error.read())
    finally:
        server.stop()
    assert got_code == code
    assert body["status"] == status
    assert {name: reading["status"] for name, reading in body["dependencies"].items()} == {
        name: DOWN if name in down else UP for name in ("postgres", "neo4j", "valkey")
    }


def test_health_thread_answers_from_the_cache_when_the_loop_is_stuck(
    monkeypatch: pytest.MonkeyPatch, service_loop: asyncio.AbstractEventLoop
) -> None:
    """A wedged event loop must not hang the health server's thread past the probe timeout."""
    probe = _probe()
    checker = DependencyHealth({"postgres": probe}, timeout=0.05)
    monkeypatch.setattr("api.dependency_health.THREAD_WAIT_MARGIN_SECONDS", 0.05)
    unblock = threading.Event()
    service_loop.call_soon_threadsafe(unblock.wait, 5)  # blocks the loop the way a synchronous call would

    started = time.monotonic()
    readings = checker.refresh_from_thread(service_loop)
    elapsed = time.monotonic() - started
    unblock.set()

    assert readings == {}  # nothing probed yet, and the thread did not wait for the loop to come back
    assert elapsed < 2
