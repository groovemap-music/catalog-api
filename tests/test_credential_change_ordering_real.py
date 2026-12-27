"""A credential change and the sessions it ends, ordered by the database: REAL PostgreSQL and REAL Valkey.

The review of gm-catalog-api-l620 found two ways a session outlived the change meant to end it (gm-catalog-api-fps4):

* ``mint_token`` only inserted a row. A request whose session was checked before a password change could insert
  after the change's ``REVOKE_APP_TOKENS_SQL`` had run, and its app token, which never expires, survived. The same
  held for an erasure and a deactivation.
* Ending JWT sessions rested on the Valkey marker, whose lifetime the operator CLI took from its own environment:
  shorter than the API's, the marker expired while the sessions it had to end were still valid.

Each interleaving is forced, never left to timing:

* **checked before, inserted after**: the mint is held at a gate after its session passed, until the change has
  committed; the mint must then create nothing;
* **mint during the change**: the change is parked inside its own transaction, holding the account row, while the
  mint arrives; the mint must wait for the commit and then create nothing;
* **mint first**: the mint holds the account row when the change arrives; the change must end its token too.

Every one of the first two fails on 1c64e3d (the mint answers 201 and its token works). Opt-in, in the
``just integration-valkey`` lane, with that lane's throwaway containers and fixtures.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import httpx
import psycopg
import pytest
import valkey as valkey_py
from common import AsyncPostgreSQLPool

import api.activity as activity_module
import api.app_tokens as app_tokens_module
import api.auth as auth_module
import api.routers.activity as activity_router
import api.routers.auth as auth_router
from api import admin_setup
from api.config import ApiConfig
from tests.conftest import TEST_USER_EMAIL, TEST_USER_ID
from tests.test_session_end_real import _account, _bearer, _cli_conninfo, _cli_revoker, _session, _sign_in, stack
from tests.test_valkey_noeviction_real import (
    _MARKER_KEY,
    _NEW_PASSWORD,
    _PASSWORD,
    _RESET_TOKEN,
    _seed_reset_token,
    config,
    http,
    pool,
    services,
    valkey,
    wire,
)


__all__ = ["config", "http", "pool", "services", "stack", "valkey", "wire"]

pytestmark = [pytest.mark.integration, pytest.mark.valkey_noeviction, pytest.mark.asyncio]

_THIRD_PASSWORD = "amber-falcon-meadow-17"
_MINT = "/api/user/app-tokens"
_MINT_BODY = {"name": "raced", "scopes": ["consent:read"]}
_WAIT_SECONDS = 15.0

Change = Callable[[], Awaitable[Any]]


@pytest.fixture(autouse=True)
def _clean_activity() -> Any:
    yield
    activity_module.forget_subject(str(TEST_USER_ID))


# ---------------------------------------------------------------------------
# Forcing the interleavings
# ---------------------------------------------------------------------------


class _MintGate:
    """``app_tokens``' pool, holding each mint after its session was checked and before its statement runs."""

    def __init__(self, inner: AsyncPostgreSQLPool) -> None:
        self._inner = inner
        self.reached = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def connection(self) -> AsyncIterator[Any]:
        self.reached.set()
        await self.release.wait()
        async with self._inner.connection() as conn:
            yield conn


@pytest.fixture
def gate(stack: None, pool: AsyncPostgreSQLPool, monkeypatch: pytest.MonkeyPatch) -> _MintGate:  # noqa: ARG001
    held = _MintGate(pool)
    monkeypatch.setattr(app_tokens_module, "_pool", held)
    return held


async def _direct(config: ApiConfig) -> psycopg.AsyncConnection[Any]:
    """A connection of its own, outside the app's pool: to hold a lock, or to watch who waits on one."""
    return await psycopg.AsyncConnection.connect(_cli_conninfo(config))


async def _until_waiting_on_a_lock(config: ApiConfig, fragment: str, request: asyncio.Task[Any] | None = None) -> None:
    """Return once a backend running ``fragment`` waits on a row lock (or ``request`` already finished without waiting)."""
    async with await _direct(config) as watcher:
        await watcher.set_autocommit(True)
        deadline = time.monotonic() + _WAIT_SECONDS
        while time.monotonic() < deadline:
            if request is not None and request.done():
                return
            cur = await watcher.execute(
                "SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock' AND position(%s in query) > 0",
                (fragment,),
            )
            row = await cur.fetchone()
            if row is not None and row[0] > 0:
                return
            await asyncio.sleep(0.02)
    raise AssertionError(f"nothing running {fragment!r} ever waited on a lock")


class _Parked:
    """Stops a change once, inside its transaction, after it has written the account row."""

    def __init__(self) -> None:
        self.parked = asyncio.Event()
        self.go = asyncio.Event()
        self._used = False

    async def hold(self) -> None:
        if self._used:
            return
        self._used = True
        self.parked.set()
        await asyncio.wait_for(self.go.wait(), _WAIT_SECONDS)


class _ParkedRevoker:
    """The CLI's revoker, stopping at its first stamp: the CLI has updated the row and revoked tokens, uncommitted."""

    def __init__(self, inner: admin_setup.SessionRevoker) -> None:
        self.inner = inner
        self.parked = threading.Event()
        self.go = threading.Event()
        self._used = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.inner, name)

    def stamp(self, user_id: str) -> None:
        if not self._used:
            self._used = True
            self.parked.set()
            assert self.go.wait(_WAIT_SECONDS)
        self.inner.stamp(user_id)


async def _tokens(pool: AsyncPostgreSQLPool) -> tuple[int, int]:
    account = await _account(pool)
    return int(account["app_tokens"]), int(account["live_app_tokens"])


# ---------------------------------------------------------------------------
# The changes, as each caller makes them
# ---------------------------------------------------------------------------


def _change(kind: str, http: httpx.AsyncClient, config: ApiConfig, pool: AsyncPostgreSQLPool, valkey: Any, other: dict[str, str]) -> Change:
    """The whole change of ``kind``, run to its commit; ``other`` is a second session of the account."""

    async def cli() -> None:
        await asyncio.to_thread(admin_setup.reset_password, _cli_conninfo(config), TEST_USER_EMAIL, _NEW_PASSWORD, _cli_revoker(config))

    async def change() -> None:
        response = await http.post("/api/auth/change-password", json={"current_password": _PASSWORD, "new_password": _NEW_PASSWORD}, headers=other)
        assert response.status_code == 200, response.text

    async def reset() -> None:
        await _seed_reset_token(valkey)
        response = await http.post("/api/auth/reset-confirm", json={"token": _RESET_TOKEN, "new_password": _NEW_PASSWORD})
        assert response.status_code == 200, response.text

    async def erasure() -> None:
        response = await http.post("/api/user/erasure", json={"password": _PASSWORD}, headers=other)
        assert response.status_code == 202, response.text

    async def deactivation() -> None:
        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("UPDATE users SET is_active = FALSE WHERE id = %s", (TEST_USER_ID,))

    return {"cli": cli, "change": change, "reset": reset, "erasure": erasure, "deactivation": deactivation}[kind]


KINDS = ["cli", "change", "reset", "erasure", "deactivation"]


@pytest.mark.usefixtures("stack")
class TestASessionCheckedBeforeTheChangeMintsNothingAfterIt:
    @pytest.mark.parametrize("kind", KINDS)
    async def test_the_mint_waits_at_the_gate_until_the_change_committed(
        self, kind: str, gate: _MintGate, http: httpx.AsyncClient, config: ApiConfig, pool: AsyncPostgreSQLPool, valkey: Any
    ) -> None:
        first, other = await _session(http), await _session(http)
        mint = asyncio.create_task(http.post(_MINT, json=_MINT_BODY, headers=first))
        await asyncio.wait_for(gate.reached.wait(), _WAIT_SECONDS)  # `first` passed every check; nothing is inserted yet

        await _change(kind, http, config, pool, valkey, other)()
        rows_after_change = await _tokens(pool)
        gate.release.set()
        response = await mint

        assert response.status_code == 401, f"{kind}: a session older than the change minted {response.text}"
        assert await _tokens(pool) == rows_after_change, "and no row was created"
        if kind == "deactivation":
            # Switched back on, the account still has no token from the session that predates the switch-off.
            async with pool.connection() as conn, conn.cursor() as cur:
                await cur.execute("UPDATE users SET is_active = TRUE WHERE id = %s", (TEST_USER_ID,))
            assert await _tokens(pool) == rows_after_change


@pytest.mark.usefixtures("stack")
class TestAMintThatArrivesDuringTheChangeWaitsForItAndMintsNothing:
    async def _parked_change(
        self,
        kind: str,
        http: httpx.AsyncClient,
        config: ApiConfig,
        pool: AsyncPostgreSQLPool,
        valkey: Any,
        other: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> tuple[Callable[[], Awaitable[None]], asyncio.Task[Any]]:
        """Start the change and return once it holds the account row inside its open transaction."""
        if kind == "cli":
            revoker = _ParkedRevoker(_cli_revoker(config))
            task = asyncio.create_task(
                asyncio.to_thread(admin_setup.reset_password, _cli_conninfo(config), TEST_USER_EMAIL, _NEW_PASSWORD, revoker)  # type: ignore[arg-type]
            )
            assert await asyncio.to_thread(revoker.parked.wait, _WAIT_SECONDS)

            async def release_cli() -> None:
                revoker.go.set()

            return release_cli, task

        if kind == "deactivation":
            holder = await _direct(config)
            await holder.execute("UPDATE users SET is_active = FALSE WHERE id = %s", (TEST_USER_ID,))

            async def commit() -> None:
                await holder.commit()
                await holder.close()

            return commit, asyncio.create_task(asyncio.sleep(0))

        parked = _Parked()
        if kind in {"change", "reset"}:
            # Inside _commit_password_change's transaction: the row is updated and the app tokens revoked.
            original_marker = auth_router._write_password_changed_marker

            async def marker(user_id: str) -> None:
                await parked.hold()
                await original_marker(user_id)

            monkeypatch.setattr(auth_router, "_write_password_changed_marker", marker)
        else:
            # Inside the erasure's transaction, right after the soft-erase locked the row.
            original_execute = activity_router.execute_sql

            async def execute(cur: Any, statement: Any, params: Any = None) -> Any:
                result = await original_execute(cur, statement, params)
                if statement is activity_router._SOFT_ERASE_USER:
                    await parked.hold()
                return result

            monkeypatch.setattr(activity_router, "execute_sql", execute)

        task = asyncio.create_task(_change(kind, http, config, pool, valkey, other)())
        await asyncio.wait_for(parked.parked.wait(), _WAIT_SECONDS)

        async def release() -> None:
            parked.go.set()

        return release, task

    @pytest.mark.parametrize("kind", KINDS)
    async def test_the_mint_is_ordered_after_the_commit(
        self, kind: str, http: httpx.AsyncClient, config: ApiConfig, pool: AsyncPostgreSQLPool, valkey: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        first, other = await _session(http), await _session(http)
        release, change = await self._parked_change(kind, http, config, pool, valkey, other, monkeypatch)

        mint = asyncio.create_task(http.post(_MINT, json=_MINT_BODY, headers=first))
        await _until_waiting_on_a_lock(config, "INSERT INTO app_tokens", mint)
        await release()
        await change
        response = await mint

        assert response.status_code == 401, f"{kind}: a mint during the change created {response.text}"
        tokens, live = await _tokens(pool)
        assert live == (1 if kind == "deactivation" else 0), "only the seeded token of a deactivated account remains, inactive"
        assert tokens == (0 if kind == "erasure" else 1), "and the mint added no row"


@pytest.mark.usefixtures("stack")
class TestAMintThatGotThereFirstIsEndedByTheChange:
    @pytest.mark.parametrize(("kind", "waits_at"), [("cli", "FOR UPDATE"), ("erasure", "UPDATE users")])
    async def test_the_change_waits_for_the_mint_and_ends_its_token(
        self, kind: str, waits_at: str, http: httpx.AsyncClient, config: ApiConfig, pool: AsyncPostgreSQLPool, valkey: Any
    ) -> None:
        first, other = await _session(http), await _session(http)
        # NO KEY UPDATE: it queues the mint (FOR SHARE) and the change (UPDATE) behind it, but not the foreign-key
        # checks of rows that reference the account, so the erasure reaches its UPDATE before it waits.
        holder = await _direct(config)
        await holder.execute("SELECT id FROM users WHERE id = %s FOR NO KEY UPDATE", (TEST_USER_ID,))

        mint = asyncio.create_task(http.post(_MINT, json=_MINT_BODY, headers=first))
        await _until_waiting_on_a_lock(config, "INSERT INTO app_tokens", mint)
        change = asyncio.create_task(_change(kind, http, config, pool, valkey, other)())
        await _until_waiting_on_a_lock(config, waits_at, change)
        await holder.commit()
        await holder.close()
        response = await mint
        await change

        assert response.status_code == 201, response.text
        app = _bearer(response.json()["token"])
        assert (await http.get("/api/user/consent", headers=app)).status_code == 401
        tokens, live = await _tokens(pool)
        assert live == 0
        if kind == "erasure":
            assert tokens == 0, "the erasure removed the token minted ahead of it, not only the ones before"


# ---------------------------------------------------------------------------
# Sessions end from password_changed_at, whatever the marker and the clocks do
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("stack")
class TestSessionsEndFromTheDatabaseRow:
    @pytest.mark.parametrize("api_clock_offset", [-3600.0, 0.0, 3600.0], ids=["api-1h-behind-postgres", "same-clock", "api-1h-ahead-of-postgres"])
    async def test_a_change_then_an_immediate_sign_in_with_the_marker_gone(
        self, api_clock_offset: float, http: httpx.AsyncClient, valkey: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A marker an earlier test stamped on the real clock is no part of this scenario.
        await valkey.delete(_MARKER_KEY)
        real_time = time.time
        monkeypatch.setattr(auth_module, "time", SimpleNamespace(time=lambda: real_time() + api_clock_offset))
        first = await _session(http)

        changed = await http.post("/api/auth/change-password", json={"current_password": _PASSWORD, "new_password": _NEW_PASSWORD}, headers=first)
        assert changed.status_code == 200, changed.text
        fresh = await _session(http, _NEW_PASSWORD)
        await valkey.delete(_MARKER_KEY)  # as if it had expired before the session

        assert (await http.get("/api/auth/me", headers=first)).status_code == 401
        assert (await http.get("/api/auth/me", headers=fresh)).status_code == 200
        assert (await _sign_in(http, _PASSWORD)).status_code == 401

    async def test_a_cli_reset_whose_marker_expires_first_still_ends_user_and_operator_sessions(
        self, http: httpx.AsyncClient, config: ApiConfig
    ) -> None:
        await asyncio.to_thread(admin_setup.add_admin, _cli_conninfo(config), TEST_USER_EMAIL, _NEW_PASSWORD, _cli_revoker(config))
        user = await _session(http, _NEW_PASSWORD)
        signed_in = await http.post("/api/admin/auth/login", json={"email": TEST_USER_EMAIL, "password": _NEW_PASSWORD})
        assert signed_in.status_code == 200, signed_in.text
        operator = _bearer(signed_in.json()["access_token"])
        assert (await http.get("/api/admin/auth/session", headers=operator)).status_code == 200

        # The CLI run where JWT_EXPIRE_MINUTES is far below the API's: a one-second marker.
        short = admin_setup.SessionRevoker(client=valkey_py.Valkey.from_url(config.valkey_url, decode_responses=True), ttl_seconds=1)
        await asyncio.to_thread(admin_setup.reset_password, _cli_conninfo(config), TEST_USER_EMAIL, _THIRD_PASSWORD, short)
        await asyncio.sleep(1.5)

        assert (await http.get("/api/auth/me", headers=user)).status_code == 401
        assert (await http.get("/api/admin/auth/session", headers=operator)).status_code == 401
        again = await http.post("/api/admin/auth/login", json={"email": TEST_USER_EMAIL, "password": _THIRD_PASSWORD})
        assert again.status_code == 200, again.text
        assert (await http.get("/api/admin/auth/session", headers=_bearer(again.json()["access_token"]))).status_code == 200

    async def test_two_changes_in_one_instant_still_move_the_credential_forward(self, pool: AsyncPostgreSQLPool, http: httpx.AsyncClient) -> None:
        """``password_changed_at`` only moves forward, even when a change carries an earlier clock than the last."""
        session = await _session(http)
        async with pool.connection() as conn, conn.cursor() as cur:
            # A future value, as a database clock stepped back since would leave it.
            await cur.execute("UPDATE users SET password_changed_at = clock_timestamp() + interval '1 hour' WHERE id = %s", (TEST_USER_ID,))
            await cur.execute("SELECT password_changed_at FROM users WHERE id = %s", (TEST_USER_ID,))
            ahead = (await cur.fetchone())[0]
            await cur.execute(auth_module.SET_PASSWORD_SQL, (auth_module._hash_password(_NEW_PASSWORD), TEST_USER_ID))
            await cur.execute("SELECT password_changed_at FROM users WHERE id = %s", (TEST_USER_ID,))
            after = (await cur.fetchone())[0]

        assert after > ahead
        assert (await http.get("/api/auth/me", headers=session)).status_code == 401
        fresh = await _session(http, _NEW_PASSWORD)
        assert (await http.get("/api/auth/me", headers=fresh)).status_code == 200
