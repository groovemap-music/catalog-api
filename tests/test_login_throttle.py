"""Per-account failed-login throttle: backoff, Retry-After, no account oracle, reset, fail-open, rehash."""

# ruff: noqa: ARG001  # several tests take the `valkey` fixture only for its side effect (it wires the fake into the router)

import asyncio
import math
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from valkey.exceptions import ConnectionError as ValkeyConnectionError
from valkey.exceptions import OutOfMemoryError

import api.login_throttle as throttle
import api.routers.auth as auth_router
from api.auth import _hash_password, _verify_password
from api.limiter import limiter
from tests.conftest import TEST_USER_EMAIL, make_sample_user_row


class FakeValkey:
    """Just enough Valkey for the throttle, with ``eval`` standing in for the reserve script.

    ``eval`` runs the script's logic in plain Python with no ``await`` inside, so it is atomic exactly as a
    server-side script is. Every command first yields to the event loop, so concurrent requests interleave
    at command boundaries the way parallel connections do. (Python cannot execute the Lua itself; the script
    is small and mirrored line for line below.)
    """

    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.ttl: dict[str, int] = {}
        self.script: str | None = None

    async def eval(self, script: str, numkeys: int, *args: object) -> list[int]:
        await asyncio.sleep(0)
        assert numkeys == 2
        self.script = script
        fail_key, lock_key = str(args[0]), str(args[1])
        now, free, base, cap, ttl = (float(a) for a in args[2:7])  # type: ignore[arg-type]
        unlock = float(self.data.get(lock_key, "0"))
        if unlock > now:
            return [1, math.ceil(unlock - now)]
        n = int(self.data.get(fail_key, "0")) + 1
        self.data[fail_key] = str(n)
        self.ttl[fail_key] = int(ttl)
        over = n - int(free)
        if over > 0:
            delay = min(base * 2 ** (min(over, 17) - 1), cap)
            self.data[lock_key] = str(now + delay)
            self.ttl[lock_key] = int(delay)
        return [0, n]

    async def delete(self, *keys: str) -> None:
        await asyncio.sleep(0)
        for key in keys:
            self.data.pop(key, None)

    async def get(self, key: str) -> str | None:
        """The revocation read sign-in makes before it hands out a token (``validate_token``)."""
        await asyncio.sleep(0)
        return self.data.get(key)


@pytest.fixture
def valkey(monkeypatch: pytest.MonkeyPatch) -> FakeValkey:
    fake = FakeValkey()
    monkeypatch.setattr(auth_router, "_valkey", fake)
    return fake


def _login(client: TestClient, password: str, email: str = TEST_USER_EMAIL, ip: str = "10.0.0.1") -> object:
    # Every call stands for a fresh address, so the per-address limit (5/minute, in process memory) never
    # decides the outcome: only the per-account throttle is under test here.
    limiter._storage.reset()
    return client.post("/api/auth/login", json={"email": email, "password": password}, headers={"X-Forwarded-For": ip})


def test_backoff_schedule_doubles_and_caps() -> None:
    assert [throttle.lock_seconds(n) for n in range(0, 4)] == [0, 0, 0, 0]
    assert throttle.lock_seconds(4) == 30
    assert throttle.lock_seconds(5) == 60
    assert throttle.lock_seconds(6) == 120
    assert throttle.lock_seconds(40) == throttle.MAX_LOCK_SECONDS


def test_wrong_passwords_for_one_account_lock_it_with_retry_after(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    """The evidence scenario: many wrong passwords for one account, each from a different address."""
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    statuses = []
    for i in range(throttle.FREE_FAILURES):
        statuses.append(_login(test_client, "wrong", ip=f"10.0.1.{i}").status_code)  # type: ignore[attr-defined]
    assert statuses == [401] * throttle.FREE_FAILURES
    locking = _login(test_client, "wrong", ip="10.0.2.1")
    assert locking.status_code == 401  # type: ignore[attr-defined]  # the failure that starts the lock still answers 401
    blocked = _login(test_client, "wrong", ip="10.0.2.2")
    assert blocked.status_code == 429  # type: ignore[attr-defined]
    assert 0 < int(blocked.headers["Retry-After"]) <= throttle.BASE_LOCK_SECONDS  # type: ignore[attr-defined]
    # Even the right password is refused while the lock holds.
    assert _login(test_client, "right-password-1", ip="10.0.2.3").status_code == 429  # type: ignore[attr-defined]


def test_unknown_account_is_throttled_identically(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    mock_cur.fetchone = AsyncMock(return_value=None)
    codes = [_login(test_client, "wrong", email="ghost@example.com", ip=f"10.1.0.{i}").status_code for i in range(throttle.FREE_FAILURES + 2)]  # type: ignore[attr-defined]
    assert codes == [401] * (throttle.FREE_FAILURES + 1) + [429]
    blocked = _login(test_client, "wrong", email="ghost@example.com", ip="10.1.1.1")
    real_body = blocked.json()  # type: ignore[attr-defined]
    assert real_body["detail"] == throttle.LOCKED_DETAIL
    assert "Retry-After" in blocked.headers  # type: ignore[attr-defined]


def test_valkey_holds_no_email(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    mock_cur.fetchone = AsyncMock(return_value=None)
    _login(test_client, "wrong", email="ghost@example.com")
    assert valkey.data
    assert all("ghost" not in key and "ghost" not in value for key, value in valkey.data.items())


def test_success_resets_the_counter(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    for _ in range(throttle.FREE_FAILURES):
        _login(test_client, "wrong")
    assert _login(test_client, "right-password-1").status_code == 200  # type: ignore[attr-defined]
    assert not valkey.data
    # Counting starts over: three more failures do not lock.
    for _ in range(throttle.FREE_FAILURES):
        assert _login(test_client, "wrong").status_code == 401  # type: ignore[attr-defined]


def test_other_accounts_are_unaffected(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    for _ in range(throttle.FREE_FAILURES + 2):
        _login(test_client, "wrong", email="victim@example.com")
    assert _login(test_client, "right-password-1", email=TEST_USER_EMAIL).status_code == 200  # type: ignore[attr-defined]


def test_valkey_down_fails_open_like_the_per_address_limiter(test_client: TestClient, mock_cur: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-address limiter lives in process memory and never blocks sign-in on a store outage; neither does this.

    A full noeviction Valkey rejects the throttle's writes but still answers the revocation reads every
    request makes, so the token sign-in issues is usable and sign-in goes ahead. (With Valkey unreachable
    altogether, no token could be used, and sign-in is a 503: tests/test_dependency_outage.py.)
    """
    broken = MagicMock()
    for name in ("eval", "delete"):
        setattr(broken, name, AsyncMock(side_effect=OutOfMemoryError("OOM command not allowed")))
    broken.get = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_router, "_valkey", broken)
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    assert _login(test_client, "wrong").status_code == 401  # type: ignore[attr-defined]  # failure path still answers 401, not 500
    assert _login(test_client, "right-password-1").status_code == 200  # type: ignore[attr-defined]


def test_outage_warning_is_rate_limited_and_leaks_nothing(test_client: TestClient, mock_cur: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = MagicMock()
    for name in ("eval", "delete"):
        setattr(broken, name, AsyncMock(side_effect=ValkeyConnectionError("down")))
    monkeypatch.setattr(auth_router, "_valkey", broken)
    monkeypatch.setattr(throttle, "_last_unavailable_warning", None)
    warnings: list[dict] = []
    monkeypatch.setattr(throttle.logger, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    for _ in range(5):
        _login(test_client, "wrong")
    assert len(warnings) == 1
    assert warnings[0]["alert"] == "login_throttle_unavailable"
    rendered = repr(warnings)
    assert TEST_USER_EMAIL not in rendered and "wrong" not in rendered and "10.0.0.1" not in rendered


def test_login_upgrades_a_legacy_hash(monkeypatch: pytest.MonkeyPatch, test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    import hashlib
    import os

    import api.auth as auth

    monkeypatch.setattr(auth, "_HASH_ITERATIONS", 150_000)  # above the legacy 100,000, as production is
    salt = os.urandom(32)
    legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", b"old-password-12", salt, 100_000).hex()
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=legacy))
    mock_cur.execute.reset_mock()
    assert _login(test_client, "old-password-12").status_code == 200  # type: ignore[attr-defined]
    updates = [c for c in mock_cur.execute.call_args_list if "UPDATE users SET hashed_password" in str(c.args[0])]
    assert len(updates) == 1
    new_hash, _user_id, old_hash = updates[0].args[1]
    assert old_hash == legacy
    assert new_hash.startswith("pbkdf2_sha256$")
    assert _verify_password("old-password-12", new_hash)
    assert "password_changed_at" not in str(updates[0].args[0])


def test_a_current_hash_is_not_rewritten(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=_hash_password("right-password-1")))
    mock_cur.execute.reset_mock()
    assert _login(test_client, "right-password-1").status_code == 200  # type: ignore[attr-defined]
    assert not [c for c in mock_cur.execute.call_args_list if "UPDATE users SET hashed_password" in str(c.args[0])]


def test_a_failed_rehash_does_not_fail_the_login(
    monkeypatch: pytest.MonkeyPatch, test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey
) -> None:
    import hashlib
    import os

    import api.auth as auth

    monkeypatch.setattr(auth, "_HASH_ITERATIONS", 150_000)  # above the legacy 100,000, as production is
    salt = os.urandom(32)
    legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", b"old-password-12", salt, 100_000).hex()
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=legacy))
    original = mock_cur.execute

    async def _execute(query: object, *args: object, **kwargs: object) -> object:
        if "UPDATE users SET hashed_password" in str(query):
            raise RuntimeError("write failed")
        return await original(query, *args, **kwargs)

    mock_cur.execute = AsyncMock(side_effect=_execute)
    assert _login(test_client, "old-password-12").status_code == 200  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_parallel_burst_gets_no_more_than_the_free_failures_through(valkey: FakeValkey) -> None:
    """The race the first version had: a burst checked the lock before any failure was recorded, so all of it passed."""
    reached_password_check = 0

    async def attempt() -> None:
        nonlocal reached_password_check
        try:
            await throttle.reserve_attempt(valkey, TEST_USER_EMAIL)
        except HTTPException:
            return
        await asyncio.sleep(0)  # the (slow) password check; the attempt is wrong
        reached_password_check += 1

    await asyncio.gather(*(attempt() for _ in range(50)))
    assert reached_password_check == throttle.FREE_FAILURES + 1  # the free ones plus the one that starts the lock


@pytest.mark.asyncio
async def test_attempts_are_counted_before_the_password_is_checked(valkey: FakeValkey) -> None:
    await throttle.reserve_attempt(valkey, TEST_USER_EMAIL)
    assert list(valkey.data.values()) == ["1"]


@pytest.mark.asyncio
async def test_reserve_script_does_check_count_and_lock_in_one_eval() -> None:
    script = throttle._RESERVE_ATTEMPT
    assert script.index("GET") < script.index("INCR") < script.index("SET")
    assert "EX" in script


@pytest.mark.asyncio
async def test_reserve_is_a_no_op_without_valkey() -> None:
    assert await throttle.reserve_attempt(None, TEST_USER_EMAIL) is None


def test_admin_login_is_throttled_and_upgrades_a_legacy_hash(monkeypatch: pytest.MonkeyPatch, test_client: TestClient, mock_cur: AsyncMock) -> None:
    import hashlib
    import os

    import api.auth as auth
    from tests.test_admin_endpoints import _make_admin_row

    monkeypatch.setattr(auth, "_HASH_ITERATIONS", 150_000)  # above the legacy 100,000, as production is
    fake = FakeValkey()
    import api.routers.admin as admin_router

    monkeypatch.setattr(admin_router, "_valkey", fake)
    salt = os.urandom(32)
    legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", b"admin-pass-long-1", salt, 100_000).hex()
    row = _make_admin_row()
    row["hashed_password"] = legacy
    mock_cur.fetchone = AsyncMock(return_value=row)
    mock_cur.execute.reset_mock()
    limiter._storage.reset()
    resp = test_client.post("/api/admin/auth/login", json={"email": row["email"], "password": "admin-pass-long-1"})
    assert resp.status_code == 200
    updates = [c for c in mock_cur.execute.call_args_list if "UPDATE users SET hashed_password" in str(c.args[0])]
    assert len(updates) == 1
    assert updates[0].args[1][2] == legacy
    assert updates[0].args[1][0].startswith("pbkdf2_sha256$")
    # And a run of wrong passwords locks it.
    codes = []
    for _ in range(throttle.FREE_FAILURES + 2):
        limiter._storage.reset()
        codes.append(test_client.post("/api/admin/auth/login", json={"email": "other-admin@example.com", "password": "wrong"}).status_code)
    assert codes[-1] == 429
