"""Password hashing runs on its own pool, off the event loop (re-judge 2026-12-26 F17).

PBKDF2 at 600,000 iterations is about 80 ms of CPU. Inline, every sign-in held every other request for that
long. These tests check that a slow password check no longer holds other requests, on both sign-in routes,
and that a known and an unknown account still cost the same.
"""

from __future__ import annotations

import asyncio
import statistics
import threading
import time
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import api.auth as auth
from api.limiter import limiter
from tests.conftest import TEST_USER_EMAIL, make_sample_user_row


USER_LOGIN = "/api/auth/login"
ADMIN_LOGIN = "/api/admin/auth/login"


def _blocking_check(release: threading.Event, threads: list[str]) -> Callable[[str, str], bool]:
    """A password check that blocks its thread until ``release`` is set (or 5 s pass), like a slow PBKDF2."""

    def check(_plain: str, _hashed: str) -> bool:
        threads.append(threading.current_thread().name)
        release.wait(timeout=5)
        return False

    return check


@pytest.mark.asyncio
@pytest.mark.parametrize("path", [USER_LOGIN, ADMIN_LOGIN])
@pytest.mark.parametrize("known", [True, False])
async def test_a_slow_password_check_does_not_hold_other_requests(
    test_client: TestClient, mock_cur: AsyncMock, monkeypatch: pytest.MonkeyPatch, path: str, known: bool
) -> None:
    """While one sign-in is inside its password check, another request on the same loop is answered.

    The check blocks until that other request has its answer. Run inline it would block the loop itself, the
    other request could not be served, and the check would only give up after 5 s.
    """
    row = make_sample_user_row()
    row["is_admin"] = True
    mock_cur.fetchone = AsyncMock(return_value=row if known else None)
    release = threading.Event()
    threads: list[str] = []
    monkeypatch.setattr(auth, "_verify_password", _blocking_check(release, threads))
    limiter._storage.reset()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=test_client.app), base_url="http://catalog-api.invalid") as client:
        started = time.monotonic()
        sign_in = asyncio.create_task(client.post(path, json={"email": TEST_USER_EMAIL, "password": "wrong-password-1"}))
        while not threads:  # the sign-in is now inside its password check
            assert time.monotonic() - started < 5, "the sign-in never reached its password check"
            await asyncio.sleep(0.005)
        other = await client.get("/health")
        served_during_check = not release.is_set()
        release.set()
        answer = await sign_in

    assert other.status_code in {200, 503}
    assert served_during_check, "the other request waited for the password check"
    assert time.monotonic() - started < 4
    assert answer.status_code == 401
    assert threads and all(name.startswith("pbkdf2") for name in threads)


@pytest.mark.asyncio
async def test_inline_hashing_would_have_held_the_loop() -> None:
    """The control for the test above: the same blocking check, run inline, stops a ticker on the loop."""
    gaps: list[float] = []

    async def ticker(stop: asyncio.Event) -> None:
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.005)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    stop = asyncio.Event()
    task = asyncio.create_task(ticker(stop))
    await asyncio.sleep(0.02)
    time.sleep(0.2)  # what `_verify_password(...)` inline was: the loop does nothing else meanwhile
    await asyncio.sleep(0.02)
    stop.set()
    await task
    assert max(gaps) >= 0.2


@pytest.mark.asyncio
async def test_real_pbkdf2_runs_beside_the_loop() -> None:
    """With the production cost, a ticker on the loop keeps ticking while four checks run.

    hashlib releases the GIL inside pbkdf2_hmac, so the pool's threads hash in parallel with the loop.
    The bound is loose (well under one check's own time) so a busy machine does not make it flaky.
    """
    stored = _hash_at(auth.PBKDF2_ITERATIONS, "correct-horse-1")
    single = time.monotonic()
    auth._verify_password("correct-horse-1", stored)
    one_check = time.monotonic() - single

    gaps: list[float] = []
    stop = asyncio.Event()

    async def ticker() -> None:
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.002)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    task = asyncio.create_task(ticker())
    results = await asyncio.gather(*(auth.verify_password("correct-horse-1", stored) for _ in range(4)))
    stop.set()
    await task
    assert results == [True] * 4
    assert gaps
    assert max(gaps) < max(one_check * 0.75, 0.02), (max(gaps), one_check)


@pytest.mark.asyncio
async def test_hash_password_runs_on_the_pool_and_verifies(monkeypatch: pytest.MonkeyPatch) -> None:
    names: list[str] = []
    original = auth._hash_password

    def recording(password: str) -> str:
        names.append(threading.current_thread().name)
        return original(password)

    monkeypatch.setattr(auth, "_hash_password", recording)
    hashed = await auth.hash_password("cobalt-heron-lantern-42")
    assert names and names[0].startswith("pbkdf2")
    assert threading.current_thread().name not in names
    assert await auth.verify_password("cobalt-heron-lantern-42", hashed)


def _hash_at(iterations: int, password: str) -> str:
    import hashlib
    import os

    salt = os.urandom(32)
    key = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, iterations)
    return f"pbkdf2_sha256${iterations}${salt.hex()}${key.hex()}"


@pytest.mark.parametrize("path", [USER_LOGIN, ADMIN_LOGIN])
def test_known_and_unknown_accounts_do_the_same_hashing_work(
    test_client: TestClient, mock_cur: AsyncMock, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Each makes one check, on the pool, at the production cost, so neither answers faster."""
    calls: list[tuple[str, int]] = []
    original = auth._verify_password

    def recording(plain: str, hashed: str) -> bool:
        calls.append((threading.current_thread().name, auth._parse_hash(hashed)[0]))
        return original(plain, hashed)

    monkeypatch.setattr(auth, "_verify_password", recording)
    row: dict[str, Any] = make_sample_user_row(hashed_password=_hash_at(auth.PBKDF2_ITERATIONS, "right-password-1"))
    row["is_admin"] = True
    for found in (row, None):
        mock_cur.fetchone = AsyncMock(return_value=found)
        limiter._storage.reset()
        assert test_client.post(path, json={"email": TEST_USER_EMAIL, "password": "wrong-password-1"}).status_code == 401
    assert len(calls) == 2
    (known_thread, known_cost), (unknown_thread, unknown_cost) = calls
    assert known_thread.startswith("pbkdf2") and unknown_thread.startswith("pbkdf2")
    assert known_cost == unknown_cost == auth.PBKDF2_ITERATIONS
    assert auth._parse_hash(auth._DUMMY_HASH)[0] == auth.PBKDF2_ITERATIONS


def test_known_and_unknown_accounts_take_the_same_time(test_client: TestClient, mock_cur: AsyncMock) -> None:
    """Measured end to end at the production cost: the medians stay within a factor of 1.5 of each other."""
    row = make_sample_user_row(hashed_password=_hash_at(auth.PBKDF2_ITERATIONS, "right-password-1"))

    def timed(found: dict[str, Any] | None) -> float:
        mock_cur.fetchone = AsyncMock(return_value=found)
        limiter._storage.reset()
        start = time.perf_counter()
        assert test_client.post(USER_LOGIN, json={"email": TEST_USER_EMAIL, "password": "wrong-password-1"}).status_code == 401
        return time.perf_counter() - start

    known = statistics.median(timed(row) for _ in range(5))
    unknown = statistics.median(timed(None) for _ in range(5))
    assert 1 / 1.5 < known / unknown < 1.5, (known, unknown)
