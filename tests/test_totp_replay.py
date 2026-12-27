"""A TOTP code is accepted once: replayed and older time steps are refused (RFC 6238 §5.2, gm-catalog-api-t0dz).

Before this, the same six-digit code returned 200 on ``/api/auth/2fa/verify`` for two different
challenge tokens in a row. The last accepted step is now claimed per user in the session Valkey by one
atomic script (``api/totp_replay.py``), on every path that accepts a code.
"""

# ruff: noqa: ARG002  # many tests take `store` / `frozen_clock` only for their side effect (wiring the fake, pinning the clock)

from __future__ import annotations

import asyncio
import base64
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pyotp
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from valkey.exceptions import ConnectionError as ValkeyConnectionError

import api.auth as auth_module
import api.routers.activity as activity_router
import api.routers.admin as admin_router
import api.routers.auth as auth_router
from api.auth import create_challenge_token, encrypt_totp_secret, get_totp_encryption_key, match_totp_step
from api.models import ErasureRequest
from api.totp_replay import CLAIM_STEP_SCRIPT, TOTP_STEP_TTL_SECONDS, accept_totp_code, claim_totp_step, step_key
from tests.conftest import TEST_JWT_SECRET, TEST_USER_EMAIL, TEST_USER_ID, make_sample_user_row


_TEST_MASTER_KEY = base64.urlsafe_b64encode(b"test-master-key-padded-to-32!!!!").decode("ascii")
_ADMIN_ID = "00000000-0000-0000-0000-000000000099"
_ADMIN_EMAIL = "admin@test.com"
# A fixed instant in the middle of a 30 s step, so "now" never straddles a boundary mid-test.
_NOW = 1_800_000_015.0
_STEP = int(_NOW // 30)
PASSWORD = "testpassword"


class StepStore:
    """Just enough Valkey for the replay guard: ``eval`` mirrors ``CLAIM_STEP_SCRIPT`` line for line.

    The mirror has no ``await`` inside, so it is atomic exactly as a server-side script is; every call first
    yields to the event loop, so concurrent requests interleave at command boundaries the way parallel
    connections do. (fakeredis cannot run Lua without ``lupa``, which this repo does not install.) Any other
    script (the login throttle's) gets its "not locked, first attempt" answer.
    """

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.down = False

    async def eval(self, script: str, numkeys: int, *args: Any) -> Any:
        await asyncio.sleep(0)
        if self.down:
            raise ValkeyConnectionError("connection refused")
        if script != CLAIM_STEP_SCRIPT:
            return [0, 1, 1]
        assert numkeys == 1
        key, step, ttl = str(args[0]), int(args[1]), int(args[2])
        stored = self.data.get(key)
        if stored is not None and int(stored) >= step:
            return 0
        self.data[key] = str(step)
        self.ttl[key] = ttl
        return 1

    async def delete(self, *keys: str) -> int:
        await asyncio.sleep(0)
        if self.down:
            raise ValkeyConnectionError("connection refused")
        return sum(self.data.pop(key, None) is not None for key in keys)


def _secret_and_encrypted() -> tuple[str, str]:
    totp_key = get_totp_encryption_key(_TEST_MASTER_KEY)
    assert totp_key is not None
    secret = pyotp.random_base32()
    return secret, encrypt_totp_secret(secret, totp_key)


def _code(secret: str, step: int = _STEP) -> str:
    return pyotp.TOTP(secret).generate_otp(step)


@pytest.fixture
def frozen_clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """Pin the clock ``match_totp_step`` reads (only inside ``api.auth``) so steps are deterministic."""
    clock = SimpleNamespace(now=_NOW)
    monkeypatch.setattr(auth_module, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


@pytest.fixture
def store(mock_valkey: AsyncMock) -> StepStore:
    """A stateful replay store behind the shared ``mock_valkey`` the routers were configured with."""
    fake = StepStore()
    mock_valkey.eval = AsyncMock(side_effect=fake.eval)
    mock_valkey.delete = AsyncMock(side_effect=fake.delete)
    return fake


@pytest.fixture
def encryption(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: ARG001  # configured routers first
    for router in (auth_router, admin_router, activity_router):
        monkeypatch.setattr(router, "_config", replace(router._config, encryption_master_key=_TEST_MASTER_KEY))


def _executed(mock_cur: AsyncMock) -> str:
    return " ".join(str(call.args[0]) for call in mock_cur.execute.call_args_list)


# ---------------------------------------------------------------------------
# The step matcher and the atomic claim
# ---------------------------------------------------------------------------


class TestMatchStep:
    def test_the_current_and_adjacent_steps_match_and_report_their_own_step(self) -> None:
        secret = pyotp.random_base32()
        for offset in (-1, 0, 1):
            assert match_totp_step(secret, _code(secret, _STEP + offset), for_time=_NOW) == _STEP + offset

    def test_a_code_outside_the_window_or_wrong_does_not_match(self) -> None:
        secret = pyotp.random_base32()
        assert match_totp_step(secret, _code(secret, _STEP - 2), for_time=_NOW) is None
        assert match_totp_step(secret, _code(secret, _STEP + 2), for_time=_NOW) is None
        wrong = next(c for c in ("000000", "111111", "222222") if all(c != _code(secret, _STEP + o) for o in (-1, 0, 1)))
        assert match_totp_step(secret, wrong, for_time=_NOW) is None


class TestClaim:
    @pytest.mark.asyncio
    async def test_the_same_step_is_accepted_once(self) -> None:
        store = StepStore()
        assert await claim_totp_step(store, TEST_USER_ID, _STEP) is True
        assert await claim_totp_step(store, TEST_USER_ID, _STEP) is False

    @pytest.mark.asyncio
    async def test_an_older_step_after_a_newer_one_is_refused(self) -> None:
        store = StepStore()
        assert await claim_totp_step(store, TEST_USER_ID, _STEP + 1) is True
        assert await claim_totp_step(store, TEST_USER_ID, _STEP) is False
        assert await claim_totp_step(store, TEST_USER_ID, _STEP - 1) is False

    @pytest.mark.asyncio
    async def test_the_next_step_is_accepted(self) -> None:
        store = StepStore()
        assert await claim_totp_step(store, TEST_USER_ID, _STEP) is True
        assert await claim_totp_step(store, TEST_USER_ID, _STEP + 1) is True

    @pytest.mark.asyncio
    async def test_steps_are_per_user(self) -> None:
        store = StepStore()
        assert await claim_totp_step(store, TEST_USER_ID, _STEP) is True
        assert await claim_totp_step(store, _ADMIN_ID, _STEP) is True

    @pytest.mark.asyncio
    async def test_two_concurrent_claims_of_one_code_yield_exactly_one_success(self, frozen_clock: SimpleNamespace) -> None:
        store = StepStore()
        secret = pyotp.random_base32()
        code = _code(secret)
        results = await asyncio.gather(*(accept_totp_code(store, TEST_USER_ID, secret, code) for _ in range(2)))
        assert sorted(results) == [False, True]

    @pytest.mark.asyncio
    async def test_the_key_outlives_every_code_that_could_still_verify(self) -> None:
        store = StepStore()
        await claim_totp_step(store, TEST_USER_ID, _STEP)
        # A step verifies while "now" is one step either side of it: up to 3 x 30 s from the earliest claim.
        assert TOTP_STEP_TTL_SECONDS >= 3 * 30 + 30
        assert store.ttl[step_key(TEST_USER_ID)] == TOTP_STEP_TTL_SECONDS
        assert step_key(TEST_USER_ID).endswith(f"totp:last_step:{TEST_USER_ID}")

    @pytest.mark.asyncio
    async def test_no_valkey_fails_closed(self) -> None:
        with pytest.raises(HTTPException) as exc:
            await accept_totp_code(None, TEST_USER_ID, pyotp.random_base32(), "123456")
        assert exc.value.status_code == 503

    @pytest.mark.asyncio
    async def test_an_unreachable_valkey_raises_rather_than_accepting(self, frozen_clock: SimpleNamespace) -> None:
        store = StepStore()
        store.down = True
        secret = pyotp.random_base32()
        with pytest.raises(ValkeyConnectionError):
            await accept_totp_code(store, TEST_USER_ID, secret, _code(secret))


# ---------------------------------------------------------------------------
# Every route that accepts a code
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("encryption")
class TestLoginVerify:
    """The reported defect: one code, two challenge tokens, two 200s."""

    def _verify(self, test_client: TestClient, code: str) -> Any:
        token = create_challenge_token(TEST_USER_ID, TEST_USER_EMAIL, TEST_JWT_SECRET)
        return test_client.post("/api/auth/2fa/verify", json={"challenge_token": token, "code": code})

    @staticmethod
    def _wire(mock_cur: AsyncMock, mock_valkey: AsyncMock, encrypted: str) -> None:
        async def _get(key: str) -> str | None:
            return TEST_USER_ID if key.startswith("2fa_challenge:") else None

        mock_valkey.get = AsyncMock(side_effect=_get)
        mock_valkey.getdel = AsyncMock(return_value=TEST_USER_ID)
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted, "totp_failed_attempts": 0, "totp_locked_until": None})

    def test_the_same_code_on_a_second_challenge_is_refused_and_counted(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        self._wire(mock_cur, mock_valkey, encrypted)
        code = _code(secret)

        first = self._verify(test_client, code)
        assert first.status_code == 200
        assert first.json()["access_token"]
        mock_cur.execute.reset_mock()

        second = self._verify(test_client, code)
        assert second.status_code == 401
        assert second.json() == {"detail": "Invalid TOTP code"}, "a replay must look exactly like a wrong code"
        assert "COALESCE(totp_failed_attempts, 0) + 1" in _executed(mock_cur), "a replay counts toward the lockout"

    def test_an_older_code_after_a_newer_one_is_refused(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        self._wire(mock_cur, mock_valkey, encrypted)

        assert self._verify(test_client, _code(secret, _STEP + 1)).status_code == 200
        older = self._verify(test_client, _code(secret, _STEP))
        assert older.status_code == 401
        assert older.json() == {"detail": "Invalid TOTP code"}

    def test_the_next_steps_code_works(
        self, test_client: TestClient, mock_cur: AsyncMock, mock_valkey: AsyncMock, store: StepStore, frozen_clock: SimpleNamespace
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        self._wire(mock_cur, mock_valkey, encrypted)

        assert self._verify(test_client, _code(secret)).status_code == 200
        frozen_clock.now = _NOW + 30
        assert self._verify(test_client, _code(secret, _STEP + 1)).status_code == 200
        assert store.data[step_key(TEST_USER_ID)] == str(_STEP + 1)

    def test_valkey_down_is_a_503_with_no_token(
        self,
        test_client: TestClient,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        self._wire(mock_cur, mock_valkey, encrypted)
        store.down = True

        response = self._verify(test_client, _code(secret))

        assert response.status_code == 503
        assert "access_token" not in response.json()
        mock_valkey.getdel.assert_not_awaited()


@pytest.mark.usefixtures("encryption")
class TestAdminLogin:
    @patch("api.routers.admin.record_audit_entry", new_callable=AsyncMock)
    def test_the_same_code_twice_is_refused_the_second_time(
        self,
        mock_audit: AsyncMock,
        test_client: TestClient,
        mock_cur: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        from tests.test_admin_endpoints import _make_admin_row

        secret, encrypted = _secret_and_encrypted()
        admin_row = {**_make_admin_row(), "totp_enabled": True}
        totp_row = {"totp_secret": encrypted, "totp_failed_attempts": 0, "totp_locked_until": None}
        mock_cur.fetchone = AsyncMock(side_effect=[admin_row, totp_row, admin_row, totp_row, {"totp_failed_attempts": 1}])
        body = {"email": _ADMIN_EMAIL, "password": "adminpassword123", "totp_code": _code(secret)}

        assert test_client.post("/api/admin/auth/login", json=body).status_code == 200
        replay = test_client.post("/api/admin/auth/login", json=body)

        assert replay.status_code == 401
        assert replay.json() == {"detail": "Invalid TOTP code"}
        assert "COALESCE(totp_failed_attempts, 0) + 1" in _executed(mock_cur)


@pytest.mark.usefixtures("encryption")
class TestEnrolAndDisable:
    def test_enrolment_confirmation_accepts_a_code_once(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        mock_cur.fetchone = AsyncMock(return_value={"totp_secret": encrypted})
        body = {"code": _code(secret)}

        assert test_client.post("/api/auth/2fa/confirm", headers=auth_headers, json=body).status_code == 200
        replay = test_client.post("/api/auth/2fa/confirm", headers=auth_headers, json=body)

        assert replay.status_code == 400
        assert replay.json() == {"detail": "Invalid TOTP code"}

    def test_disable_accepts_a_code_once(
        self,
        test_client: TestClient,
        auth_headers: dict[str, str],
        mock_cur: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        user_row = {**make_sample_user_row(), "totp_enabled": True, "totp_secret": encrypted}
        mock_cur.fetchone = AsyncMock(return_value=user_row)
        body = {"code": _code(secret), "password": PASSWORD}

        assert test_client.post("/api/auth/2fa/disable", headers=auth_headers, json=body).status_code == 200
        replay = test_client.post("/api/auth/2fa/disable", headers=auth_headers, json=body)

        assert replay.status_code == 400
        assert replay.json() == {"detail": "Invalid TOTP code"}

    def test_a_new_secret_starts_a_fresh_step_history(
        self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: AsyncMock, store: StepStore
    ) -> None:
        store.data[step_key(TEST_USER_ID)] = str(_STEP)
        mock_cur.fetchone = AsyncMock(return_value={"totp_enabled": False})
        mock_cur.rowcount = 1

        assert test_client.post("/api/auth/2fa/setup", headers=auth_headers).status_code == 200
        assert step_key(TEST_USER_ID) not in store.data

    def test_setup_refused_for_a_live_secret_keeps_its_step_history(
        self, test_client: TestClient, auth_headers: dict[str, str], mock_cur: AsyncMock, store: StepStore
    ) -> None:
        store.data[step_key(TEST_USER_ID)] = str(_STEP)
        mock_cur.fetchone = AsyncMock(return_value={"totp_enabled": True})

        assert test_client.post("/api/auth/2fa/setup", headers=auth_headers).status_code == 400
        assert store.data[step_key(TEST_USER_ID)] == str(_STEP), "forgetting a live secret's step would re-admit its codes"


@pytest.mark.usefixtures("encryption")
class TestErasureReauth:
    @pytest.mark.asyncio
    async def test_the_erasure_re_authentication_accepts_a_code_once(
        self,
        mock_cur: AsyncMock,
        mock_valkey: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        mock_cur.fetchone = AsyncMock(return_value={**make_sample_user_row(), "totp_enabled": True, "totp_secret": encrypted})
        body = ErasureRequest(password=PASSWORD, code=_code(secret))

        await activity_router._verify_erasure_credentials(TEST_USER_ID, body)
        with pytest.raises(HTTPException) as exc:
            await activity_router._verify_erasure_credentials(TEST_USER_ID, body)

        assert exc.value.status_code == 400
        assert exc.value.detail == "Invalid TOTP code"

    @pytest.mark.asyncio
    async def test_valkey_down_refuses_the_erasure_code(
        self,
        mock_cur: AsyncMock,
        store: StepStore,
        frozen_clock: SimpleNamespace,
    ) -> None:
        secret, encrypted = _secret_and_encrypted()
        mock_cur.fetchone = AsyncMock(return_value={**make_sample_user_row(), "totp_enabled": True, "totp_secret": encrypted})
        store.down = True

        with pytest.raises(ValkeyConnectionError):
            await activity_router._verify_erasure_credentials(TEST_USER_ID, ErasureRequest(password=PASSWORD, code=_code(secret)))


def test_the_shared_mock_accepts_a_fresh_step() -> None:
    """The conftest ``mock_valkey`` answers the claim script with "new step", so unrelated 2FA tests keep passing."""
    from tests.conftest import _mock_eval

    assert _mock_eval(CLAIM_STEP_SCRIPT, 1, "k", "1", "120") == 1
    assert _mock_eval("return 1", 2) == [0, 1, 1]
