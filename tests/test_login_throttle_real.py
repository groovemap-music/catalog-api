"""The failed-login throttle's Lua scripts against a REAL Valkey (opt-in: ``just integration-valkey``).

``tests/test_login_throttle.py`` drives the routes against ``FakeValkey``, a line-for-line Python mirror of the
scripts (fakeredis here has no Lua). This module runs the real scripts in a throwaway Valkey container and
checks that the mirror answers the same, that the guess rate in ``api/login_throttle.py`` holds on the real
server, and that ``catalog-admin-setup --unlock`` clears a lock the real script set.

The default checks deselect the ``integration`` marker, and the module skips unless
``CATALOG_VALKEY_INTEGRATION=1`` is set and Docker is available, so nothing here connects by default.
"""

from __future__ import annotations

import os
import random
from collections.abc import AsyncIterator, Iterator
from types import SimpleNamespace

import pytest
import pytest_asyncio
import valkey as valkey_py
import valkey.asyncio as aiovalkey
from fastapi import HTTPException

import api.login_throttle as throttle
from api import admin_setup
from tests.test_login_throttle import Clock, FakeValkey
from tests.valkey_noeviction_services import OPT_IN_ENV, Container, DockerUnavailableError, require_docker, start_valkey


pytestmark = [pytest.mark.integration, pytest.mark.valkey_noeviction, pytest.mark.asyncio(loop_scope="function")]

EMAIL = "victim@example.com"
USER_ID = "00000000-0000-0000-0000-0000000000aa"


@pytest.fixture(scope="module")
def container() -> Iterator[Container]:
    if os.environ.get(OPT_IN_ENV) != "1":
        pytest.skip(f"opt-in: set {OPT_IN_ENV}=1 (use `just integration-valkey`)")
    try:
        require_docker()
    except DockerUnavailableError as exc:
        pytest.skip(str(exc))
    started = start_valkey()
    try:
        yield started
    finally:
        started.remove()


@pytest_asyncio.fixture
async def real(container: Container) -> AsyncIterator[aiovalkey.Valkey]:
    client = aiovalkey.Valkey(host=container.host, port=container.port, decode_responses=True)
    await client.flushall()
    try:
        yield client
    finally:
        await client.flushall()
        await client.aclose()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(throttle, "time", SimpleNamespace(time=lambda: fake.now, monotonic=lambda: fake.now))
    return fake


async def _attempt(client: object, address: str) -> tuple[str, int | bool]:
    try:
        counted = await throttle.reserve_attempt(client, EMAIL, address, USER_ID)
    except HTTPException as exc:
        return "locked", int(exc.headers["Retry-After"])  # type: ignore[index]
    return "counted", counted


async def test_the_python_mirror_answers_like_the_real_scripts(real: aiovalkey.Valkey, clock: Clock) -> None:
    """Random attempts, successes and waits, played against both; every answer and every counter must match.

    The scripts read the throttle's clock (``ARGV[1]``), which moves hours here; the real server expires keys
    on its own clock, which moves seconds. So each key the fake expires (on the throttle's clock, with the TTL
    the script set) is deleted from the real server at the same moment: what is compared is the scripts' logic.
    """
    fake = FakeValkey(clock)
    rng = random.Random(20261226)  # noqa: S311  # a reproducible schedule, not a secret
    addresses = [f"203.0.113.{i}" for i in range(12)] + ["198.51.100.7"]
    for step in range(1500):
        address = rng.choice(addresses)
        real_answer = await _attempt(real, address)
        fake_answer = await _attempt(fake, address)
        assert real_answer == fake_answer, (step, address)
        if real_answer[0] == "counted" and (address == "198.51.100.7" or rng.random() < 0.02):
            for client, answer in ((real, real_answer), (fake, fake_answer)):
                await throttle.record_success(client, EMAIL, address, counted_account=bool(answer[1]))
                await throttle.remember_address(client, USER_ID, address, clock.now)
        clock.advance(rng.choice([0, 1, 5, 30, 120, 600]))
        for key, at in list(fake.expires.items()):
            if at <= clock.now:
                fake._live(key)
                await real.delete(key)
        if step % 100 == 0:
            for key in throttle._keys(EMAIL, address)[::2]:  # the two counters
                assert (await real.get(key)) == fake.live_keys().get(key), (step, key)
            known = throttle.known_key(USER_ID)
            assert {k: float(v) for k, v in (await real.hgetall(known)).items()} == {k: float(v) for k, v in fake.live_hash(known).items()}, step


async def test_a_distributed_attacker_gets_the_documented_guesses_an_hour(real: aiovalkey.Valkey, clock: Clock) -> None:
    per_hour = []
    attempt = 0
    for _hour in range(2):
        reached = 0
        for _ in range(3600):
            attempt += 1
            if (await _attempt(real, f"addr-{attempt}"))[0] == "counted":
                reached += 1
            clock.advance(1)
        per_hour.append(reached)
    assert per_hour == [18, 4]


async def test_the_cli_unlock_clears_a_lock_the_real_script_set(real: aiovalkey.Valkey, container: Container) -> None:
    for _ in range(throttle.FREE_FAILURES + 1):
        await throttle.reserve_attempt(real, EMAIL, "198.51.100.9", USER_ID)
    for i in range(throttle.ACCOUNT_FREE_FAILURES - throttle.FREE_FAILURES):
        await throttle.reserve_attempt(real, EMAIL, f"203.0.113.{i}", USER_ID)
    assert (await _attempt(real, "192.0.2.1"))[0] == "locked"
    assert (await _attempt(real, "198.51.100.9"))[0] == "locked"

    sync = valkey_py.Valkey(host=container.host, port=container.port, decode_responses=True)
    try:
        assert admin_setup.unlock_sign_in(sync, EMAIL) > 0
    finally:
        sync.close()

    assert (await _attempt(real, "192.0.2.1"))[0] == "counted"
    assert (await _attempt(real, "198.51.100.9"))[0] == "counted"


async def test_the_known_address_cap_matches_the_mirror(real: aiovalkey.Valkey, clock: Clock) -> None:
    fake = FakeValkey(clock)
    for i in range(throttle.MAX_KNOWN_ADDRESSES + 7):
        for client in (real, fake):
            await throttle.remember_address(client, USER_ID, f"100.64.0.{i}", clock.now)
        clock.advance(1 if i % 3 else throttle.KNOWN_ADDRESS_TTL_SECONDS // 4)
    known = throttle.known_key(USER_ID)
    real_fields = await real.hgetall(known)
    assert len(real_fields) <= throttle.MAX_KNOWN_ADDRESSES
    assert set(real_fields) == set(fake.live_hash(known))
    assert 0 < await real.ttl(known) <= throttle.KNOWN_ADDRESS_TTL_SECONDS


async def test_the_password_marker_gate_matches_the_mirror(real: aiovalkey.Valkey, clock: Clock) -> None:
    """The remember script skips a credential issued at or before ``password_changed`` on the real server too."""
    fake = FakeValkey(clock)
    marker = f"{clock.now:.6f}"
    await real.set(f"password_changed:{USER_ID}", marker, ex=3600)
    fake._set(f"password_changed:{USER_ID}", marker, 3600)
    for address, issued_at in (
        ("203.0.113.1", clock.now - 1),
        ("203.0.113.2", clock.now),
        ("203.0.113.3", clock.now + 0.000001),
        ("203.0.113.4", None),
    ):
        for client in (real, fake):
            await throttle.remember_address(client, USER_ID, address, issued_at)
    known = throttle.known_key(USER_ID)
    assert set(await real.hgetall(known)) == set(fake.live_hash(known)) == {throttle._known_field(USER_ID, "203.0.113.3")}
