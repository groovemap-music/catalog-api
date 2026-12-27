"""Sessions end when an account's password, status or existence changes: REAL PostgreSQL and REAL Valkey.

A review of 2026-12-26 (gm-catalog-api-l620) found three ways a session outlived the change that should have ended it,
each shown live on the dev stack, and this module replays each one against real servers:

* ``catalog-admin-setup --email`` was the only reset without email. It made an ordinary user an
  operator and left their old sessions and app tokens working. ``--reset-password`` now keeps the role,
  and every CLI password write revokes what an API password change revokes.
* Erasure revoked only the caller's own token, and ``require_user`` never read ``is_active``, so a
  second session of an erased (or deactivated) account kept reading, exporting and writing new rows.
* Signing in with the new password in the same second as the change answered 401.

Every scenario holds two sessions and an app token, drives the HTTP routes through the real app, and reads
the rows back from PostgreSQL. Opt-in, in the ``just integration-valkey`` lane: it reuses that lane's
throwaway containers and fixtures, and nothing here runs in the default checks.
"""

from __future__ import annotations

import asyncio
from typing import Any
from uuid import uuid4

import httpx
import pytest
import valkey as valkey_py
from common import AsyncPostgreSQLPool
from psycopg.rows import dict_row

import api.activity as activity_module
import api.app_tokens as app_tokens_module
import api.identity as identity_module
import api.routers.activity as activity_router
from api import admin_setup
from api.admin_auth import longest_token_lifetime_seconds
from api.config import ApiConfig
from api.models import CLIENT_REPORTABLE_OUTCOMES
from tests.conftest import TEST_USER_EMAIL, TEST_USER_ID
from tests.test_valkey_noeviction_real import _NEW_PASSWORD, _PASSWORD, config, http, pool, services, valkey, wire


__all__ = ["config", "http", "pool", "services", "valkey", "wire"]

pytestmark = [pytest.mark.integration, pytest.mark.valkey_noeviction, pytest.mark.asyncio]


class _Graph:
    """The erasure's Neo4j step, reachable: it accepts the DETACH DELETE and records nothing else."""

    def session(self) -> _Graph:
        return self

    async def __aenter__(self) -> _Graph:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def run(self, *_args: Any, **_kwargs: Any) -> None:
        return None


@pytest.fixture
def stack(wire: Any, config: ApiConfig, pool: AsyncPostgreSQLPool, valkey: Any, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG001
    """Wire the account, app-token and activity routes too (the shared ``wire`` covers auth and admin)."""
    monkeypatch.setattr(app_tokens_module, "_pool", pool)
    monkeypatch.setattr(identity_module, "_pool", pool)
    activity_module.configure(pool, valkey)
    activity_router.configure(pool, valkey, _Graph(), config)


def _bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _sign_in(http: httpx.AsyncClient, password: str = _PASSWORD) -> httpx.Response:
    return await http.post("/api/auth/login", json={"email": TEST_USER_EMAIL, "password": password})


async def _session(http: httpx.AsyncClient, password: str = _PASSWORD) -> dict[str, str]:
    response = await _sign_in(http, password)
    assert response.status_code == 200, response.text
    return _bearer(response.json()["access_token"])


async def _app_token(http: httpx.AsyncClient, session: dict[str, str]) -> dict[str, str]:
    response = await http.post(
        "/api/user/app-tokens",
        json={"name": "crate", "scopes": ["consent:read", "consent:write", "activity:write"]},
        headers=session,
    )
    assert response.status_code == 201, response.text
    return _bearer(response.json()["token"])


async def _holds(http: httpx.AsyncClient, first: dict[str, str], second: dict[str, str], app: dict[str, str]) -> list[int]:
    """What the two sessions and the app token get on a route each can normally use."""
    return [
        (await http.get("/api/auth/me", headers=first)).status_code,
        (await http.get("/api/auth/me", headers=second)).status_code,
        (await http.get("/api/user/consent", headers=app)).status_code,
    ]


async def _account(pool: AsyncPostgreSQLPool) -> dict[str, Any]:
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await cur.execute(
            """
            SELECT u.is_admin, u.is_active, u.password_changed_at,
                   (SELECT count(*) FROM app_tokens t WHERE t.user_id = u.id) AS app_tokens,
                   (SELECT count(*) FROM app_tokens t WHERE t.user_id = u.id AND t.revoked_at IS NULL) AS live_app_tokens,
                   (SELECT count(*) FROM activity.user_subjects s WHERE s.user_id = u.id) AS subject_links,
                   (SELECT count(*) FROM activity.consent_grants c WHERE c.user_id = u.id) AS consent_rows,
                   (SELECT count(*) FROM activity.events) AS events
            FROM users u WHERE u.id = %s
            """,
            (TEST_USER_ID,),
        )
        row = await cur.fetchone()
    assert row is not None
    return dict(row)


def _cli_revoker(config: ApiConfig) -> admin_setup.SessionRevoker:
    """The CLI's own revoker, pointed at the same real Valkey the API reads."""
    client = valkey_py.Valkey.from_url(config.valkey_url, decode_responses=True)
    return admin_setup.SessionRevoker(client=client, ttl_seconds=longest_token_lifetime_seconds(config.jwt_expire_minutes))


def _cli_conninfo(config: ApiConfig) -> str:
    host, port = config.postgres_host.split(":")
    return f"host={host} port={port} user={config.postgres_username} password={config.postgres_password} dbname={config.postgres_database}"


@pytest.fixture(autouse=True)
def _clean_activity() -> Any:
    yield
    activity_module.forget_subject(str(TEST_USER_ID))


@pytest.mark.usefixtures("stack")
class TestTheOperatorResetKeepsTheRoleAndEndsEverySession:
    async def test_reset_password_from_the_cli(self, http: httpx.AsyncClient, pool: AsyncPostgreSQLPool, config: ApiConfig) -> None:
        first, second = await _session(http), await _session(http)
        app = await _app_token(http, first)
        assert await _holds(http, first, second, app) == [200, 200, 200]

        await asyncio.to_thread(admin_setup.reset_password, _cli_conninfo(config), TEST_USER_EMAIL, _NEW_PASSWORD, _cli_revoker(config))

        assert await _holds(http, first, second, app) == [401, 401, 401]
        account = await _account(pool)
        assert account["is_admin"] is False, "a reset never grants operator rights"
        assert account["password_changed_at"] is not None
        assert account["live_app_tokens"] == 0
        # Straight away, in whatever second the reset landed in: the new password signs in and works.
        fresh = await _session(http, _NEW_PASSWORD)
        assert (await http.get("/api/auth/me", headers=fresh)).status_code == 200
        assert (await _sign_in(http, _PASSWORD)).status_code == 401
        admin = await http.post("/api/admin/auth/login", json={"email": TEST_USER_EMAIL, "password": _NEW_PASSWORD})
        assert admin.status_code == 403, "still not an operator"

    async def test_promoting_with_email_is_the_explicit_grant_and_also_ends_every_session(
        self, http: httpx.AsyncClient, pool: AsyncPostgreSQLPool, config: ApiConfig
    ) -> None:
        first, second = await _session(http), await _session(http)
        app = await _app_token(http, first)

        await asyncio.to_thread(admin_setup.add_admin, _cli_conninfo(config), TEST_USER_EMAIL, _NEW_PASSWORD, _cli_revoker(config))

        assert await _holds(http, first, second, app) == [401, 401, 401]
        assert (await _account(pool))["is_admin"] is True
        admin = await http.post("/api/admin/auth/login", json={"email": TEST_USER_EMAIL, "password": _NEW_PASSWORD})
        assert admin.status_code == 200, admin.text
        admin_session = _bearer(admin.json()["access_token"])
        assert (await http.get("/api/admin/auth/session", headers=admin_session)).status_code == 200

        await asyncio.to_thread(admin_setup.demote_admin, _cli_conninfo(config), TEST_USER_EMAIL)

        assert (await http.get("/api/admin/auth/session", headers=admin_session)).status_code == 403
        assert (await _account(pool))["is_admin"] is False

    async def test_change_password_through_the_api_then_sign_in_at_once(self, http: httpx.AsyncClient, pool: AsyncPostgreSQLPool) -> None:
        first, second = await _session(http), await _session(http)
        app = await _app_token(http, first)

        changed = await http.post("/api/auth/change-password", json={"current_password": _PASSWORD, "new_password": _NEW_PASSWORD}, headers=first)
        assert changed.status_code == 200, changed.text
        signed_in = await _sign_in(http, _NEW_PASSWORD)

        assert signed_in.status_code == 200, signed_in.text
        assert (await http.get("/api/auth/me", headers=_bearer(signed_in.json()["access_token"]))).status_code == 200
        assert await _holds(http, first, second, app) == [401, 401, 401]
        assert (await _account(pool))["live_app_tokens"] == 0


@pytest.mark.usefixtures("stack")
class TestAnAccountSwitchedOffHoldsNoSession:
    async def _try_everything(self, http: httpx.AsyncClient, session: dict[str, str], app: dict[str, str]) -> dict[str, int]:
        outcome = {"event_type": CLIENT_REPORTABLE_OUTCOMES[0], "impression_id": str(uuid4()), "item_id": str(uuid4())}
        return {
            "me": (await http.get("/api/auth/me", headers=session)).status_code,
            "mint": (await http.post("/api/user/app-tokens", json={"name": "late", "scopes": ["consent:read"]}, headers=session)).status_code,
            "consent": (await http.put("/api/user/consent/model_training", json={"granted": True}, headers=session)).status_code,
            "event": (await http.post("/api/activity/events", json=outcome, headers=session)).status_code,
            "export": (await http.get("/api/user/export", headers=session)).status_code,
            "app read": (await http.get("/api/user/consent", headers=app)).status_code,
            "app consent": (await http.put("/api/user/consent/product_analytics", json={"granted": True}, headers=app)).status_code,
            "app event": (await http.post("/api/activity/events", json=outcome, headers=app)).status_code,
        }

    async def test_erasure_ends_the_other_session_and_nothing_writes_afterwards(self, http: httpx.AsyncClient, pool: AsyncPostgreSQLPool) -> None:
        first, second = await _session(http), await _session(http)
        app = await _app_token(http, second)

        erased = await http.post("/api/user/erasure", json={"password": _PASSWORD}, headers=first)
        assert erased.status_code == 202, erased.text
        assert erased.json()["incomplete"] == []
        after_erasure = await _account(pool)

        attempts = await self._try_everything(http, second, app)

        assert attempts == dict.fromkeys(attempts, 401), attempts
        assert (await http.get("/api/auth/me", headers=first)).status_code == 401
        after_attempts = await _account(pool)
        assert after_attempts == after_erasure, "no request from the erased account wrote a row"
        assert after_attempts["is_active"] is False
        assert (after_attempts["app_tokens"], after_attempts["subject_links"], after_attempts["events"]) == (0, 0, 0)

    async def test_deactivation_by_hand_ends_every_session_at_once(self, http: httpx.AsyncClient, pool: AsyncPostgreSQLPool) -> None:
        first, second = await _session(http), await _session(http)
        app = await _app_token(http, first)
        assert await _holds(http, first, second, app) == [200, 200, 200]

        async with pool.connection() as conn, conn.cursor() as cur:
            await cur.execute("UPDATE users SET is_active = FALSE WHERE id = %s", (TEST_USER_ID,))
        before = await _account(pool)

        attempts = await self._try_everything(http, second, app)

        assert attempts == dict.fromkeys(attempts, 401), attempts
        assert (await http.get("/api/auth/me", headers=first)).status_code == 401
        assert await _account(pool) == before, "no request from the deactivated account wrote a row"
        assert (await _sign_in(http)).status_code == 401
