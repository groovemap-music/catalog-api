"""Failed-login throttle: per account and address, account-wide, over time, on both sign-in routes.

Re-judge 2026-12-26 F2: a lock keyed on the email alone let four wrong guesses an hour from anywhere keep
the owner (and the admin console) locked out. These tests drive the routes from distinct client addresses
on a controllable clock, so "the owner still signs in" is checked over hours, not for one attempt.
"""

# ruff: noqa: ARG001  # several tests take the `valkey` fixture only for its side effect (it wires the fake into the routers)

from __future__ import annotations

import asyncio
import math
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request
from valkey.exceptions import ConnectionError as ValkeyConnectionError
from valkey.exceptions import OutOfMemoryError

import api.login_throttle as throttle
import api.routers.admin as admin_router
import api.routers.auth as auth_router
from api.auth import _hash_password, _verify_password
from api.limiter import limiter
from tests.conftest import TEST_USER_EMAIL, TEST_USER_ID, make_sample_user_row


USER_LOGIN = "/api/auth/login"
ADMIN_LOGIN = "/api/admin/auth/login"
OWNER_IP = "198.51.100.7"
RIGHT = "right-password-1"


class Clock:
    """The throttle's wall clock (``time.time``), moved by hand."""

    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def advance(self, seconds: float) -> None:
        self.now += seconds


class FakeValkey:
    """Just enough Valkey for the throttle, with ``eval`` standing in for the reserve script.

    ``eval`` runs the script's logic in plain Python with no ``await`` inside, so it is atomic exactly as a
    server-side script is. Every command first yields to the event loop, so concurrent requests interleave
    at command boundaries the way parallel connections do. Keys expire on the shared clock. (Python cannot
    execute the Lua itself; the script is mirrored line for line below, and
    ``tests/test_login_throttle_real.py`` runs the real script against a real Valkey.)
    """

    def __init__(self, clock: Clock) -> None:
        self.clock = clock
        self.data: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.sets: dict[str, set[str]] = {}
        self.expires: dict[str, float] = {}

    def _live(self, key: str) -> str | None:
        if key in self.expires and self.expires[key] <= self.clock.now:
            self.data.pop(key, None)
            self.hashes.pop(key, None)
            self.sets.pop(key, None)
            self.expires.pop(key, None)
        return self.data.get(key)

    def live_hash(self, key: str) -> dict[str, str]:
        self._live(key)
        return dict(self.hashes.get(key, {}))

    def _remember(self, key: str, field: str, now: float, ttl: float, limit: int) -> None:
        fields = self.hashes.setdefault(key, {})
        fields[field] = str(now)
        self.expires[key] = now + ttl
        if len(fields) > limit:
            for name, seen in list(fields.items()):
                if float(seen) <= now - ttl:
                    del fields[name]
            for name, _ in sorted(fields.items(), key=lambda item: float(item[1]))[: max(0, len(fields) - limit)]:
                del fields[name]

    def _set(self, key: str, value: str, ex: float | None) -> None:
        self.data[key] = value
        if ex is None:
            self.expires.pop(key, None)
        else:
            self.expires[key] = self.clock.now + ex

    def _lock_after(self, counter: str, lock: str, free: int, now: float, base: float, cap: float, ttl: float) -> int:
        n = int(self._live(counter) or "0") + 1
        self._set(counter, str(n), ttl)
        over = n - free
        if over > 0:
            delay = min(base * 2 ** (min(over, 17) - 1), cap)
            self._set(lock, str(now + delay), delay)
        return n

    async def eval(self, script: str, numkeys: int, *args: object) -> list[int] | int:
        await asyncio.sleep(0)
        if script == throttle._REFUND_ACCOUNT_ATTEMPT:
            assert numkeys == 1
            counter = str(args[0])
            if int(self._live(counter) or "0") > 0:
                self.data[counter] = str(int(self.data[counter]) - 1)
            return 0
        if script == throttle._REMEMBER_ADDRESS:
            assert numkeys == 2
            changed = self._live(str(args[1]))
            if changed is not None:
                try:
                    marker = float(changed)
                except ValueError:
                    marker = math.inf
                if float(args[6]) <= marker:  # type: ignore[arg-type]
                    return 0
            self._remember(str(args[0]), str(args[2]), float(args[3]), float(args[4]), int(args[5]))  # type: ignore[arg-type]
            return 1
        assert script == throttle._RESERVE_ATTEMPT
        assert numkeys == 5
        pair_fail, pair_lock, acct_fail, acct_lock, known_key = (str(a) for a in args[:5])
        now, free, acct_free, base, cap, ttl = (float(a) for a in args[5:11])  # type: ignore[arg-type]
        field, known_ttl = str(args[11]), float(args[12])  # type: ignore[arg-type]
        pair_unlock = float(self._live(pair_lock) or "0")
        if pair_unlock > now:
            return [1, math.ceil(pair_unlock - now)]
        known = float(self.live_hash(known_key).get(field, "0")) > now - known_ttl
        if not known:
            acct_unlock = float(self._live(acct_lock) or "0")
            if acct_unlock > now:
                return [1, math.ceil(acct_unlock - now)]
        n = self._lock_after(pair_fail, pair_lock, int(free), now, base, cap, ttl)
        if not known:
            self._lock_after(acct_fail, acct_lock, int(acct_free), now, base, cap, ttl)
            return [0, n, 1]
        return [0, n, 0]

    async def pfadd(self, key: str, *values: str) -> int:
        await asyncio.sleep(0)
        self._live(key)
        self.sets.setdefault(key, set()).update(values)
        return 1

    async def pfcount(self, key: str) -> int:
        await asyncio.sleep(0)
        self._live(key)
        return len(self.sets.get(key, set()))

    async def expire(self, key: str, seconds: int) -> int:
        await asyncio.sleep(0)
        self.expires[key] = self.clock.now + seconds
        return 1

    async def delete(self, *keys: str) -> int:
        await asyncio.sleep(0)
        return sum(1 for key in keys if self.data.pop(key, None) is not None or self.hashes.pop(key, None) is not None)

    async def set(self, key: str, value: str, ex: int | None = None) -> None:
        await asyncio.sleep(0)
        self._set(key, value, ex)

    async def get(self, key: str) -> str | None:
        """The revocation read sign-in makes before it hands out a token (``validate_token``)."""
        await asyncio.sleep(0)
        return self._live(key)

    def live_keys(self) -> dict[str, str]:
        return {key: value for key in list(self.data) if (value := self._live(key)) is not None}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(throttle, "time", SimpleNamespace(time=lambda: fake.now, monotonic=lambda: fake.now))
    return fake


@pytest.fixture
def valkey(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> FakeValkey:
    fake = FakeValkey(clock)
    monkeypatch.setattr(auth_router, "_valkey", fake)
    monkeypatch.setattr(admin_router, "_valkey", fake)
    return fake


def _login(
    test_client: TestClient,
    password: str,
    email: str = TEST_USER_EMAIL,
    ip: str = "10.0.0.1",
    path: str = USER_LOGIN,
    headers: dict[str, str] | None = None,
) -> object:
    """Sign in from client address ``ip``: the address Uvicorn hands the app (``request.client.host``)."""
    # The per-address limit (5/minute, in process memory) is reset so only the throttle under test decides.
    limiter._storage.reset()
    client = TestClient(test_client.app, client=(ip, 50000))
    return client.post(path, json={"email": email, "password": password}, headers=headers or {})


def _account(mock_cur: AsyncMock, email: str = TEST_USER_EMAIL, *, admin: bool = False) -> None:
    row = make_sample_user_row(email=email, hashed_password=_hash_password(RIGHT))
    row["is_admin"] = admin
    row["totp_enabled"] = False
    mock_cur.fetchone = AsyncMock(return_value=row)


def _code(response: object) -> int:
    return response.status_code  # type: ignore[attr-defined,no-any-return]


# --------------------------------------------------------------------------- #
# Schedule
# --------------------------------------------------------------------------- #
def test_backoff_schedule_doubles_and_caps() -> None:
    assert [throttle.lock_seconds(n) for n in range(0, 4)] == [0, 0, 0, 0]
    assert throttle.lock_seconds(4) == 30
    assert throttle.lock_seconds(5) == 60
    assert throttle.lock_seconds(6) == 120
    assert throttle.lock_seconds(40) == throttle.MAX_LOCK_SECONDS
    assert throttle.lock_seconds(throttle.ACCOUNT_FREE_FAILURES, free=throttle.ACCOUNT_FREE_FAILURES) == 0
    assert throttle.lock_seconds(throttle.ACCOUNT_FREE_FAILURES + 1, free=throttle.ACCOUNT_FREE_FAILURES) == 30


# --------------------------------------------------------------------------- #
# F2: strangers cannot lock the owner out
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("path", [USER_LOGIN, ADMIN_LOGIN])
def test_the_judges_scenario_no_longer_locks_the_owner_out(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey, path: str) -> None:
    """Eight wrong passwords from eight addresses used to lock the account; the owner now signs in from their own."""
    _account(mock_cur, admin=True)
    codes = [_code(_login(test_client, "wrong", ip=f"203.0.113.{i}", path=path)) for i in range(8)]
    assert codes == [401] * 8  # no address made more than one guess, and the account-wide allowance is not spent
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP, path=path)) == 200


@pytest.mark.parametrize("path", [USER_LOGIN, ADMIN_LOGIN])
def test_a_distributed_attack_never_locks_the_owner_out_over_hours(
    test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey, clock: Clock, path: str
) -> None:
    """Over three hours a stranger guesses from a fresh address every minute; the owner signs in every 20 minutes."""
    _account(mock_cur, admin=True)
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP, path=path)) == 200  # the owner has signed in from home before
    owner_codes, attacker_codes = [], []
    for minute in range(1, 181):
        clock.advance(60)
        attacker_codes.append(_code(_login(test_client, "wrong", ip=f"203.0.{minute // 250}.{minute % 250}", path=path)))
        if minute % 20 == 0:
            owner_codes.append(_code(_login(test_client, RIGHT, ip=OWNER_IP, path=path)))
    assert owner_codes == [200] * 9
    # The stranger was held to the account-wide lock the whole time.
    assert 429 in attacker_codes
    # 18 guesses in the first hour, then 4 an hour (test_guesses_an_hour_for_a_distributed_attacker).
    assert attacker_codes.count(401) <= 18 + 4 * 2


def test_a_stranger_at_the_lock_limit_keeps_the_owner_out_only_of_new_addresses(
    test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey, clock: Clock
) -> None:
    _account(mock_cur)
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP)) == 200
    for i in range(throttle.ACCOUNT_FREE_FAILURES + 1):
        assert _code(_login(test_client, "wrong", ip=f"203.0.113.{i}")) == 401
    # The account-wide lock is on: a new address is refused, even with the right password...
    refused = _login(test_client, RIGHT, ip="192.0.2.55")
    assert _code(refused) == 429
    assert 0 < int(refused.headers["Retry-After"]) <= throttle.BASE_LOCK_SECONDS  # type: ignore[attr-defined]
    # ...an address the account signed in from is not.
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP)) == 200
    # And the lock ends on its own.
    clock.advance(throttle.BASE_LOCK_SECONDS + 1)
    assert _code(_login(test_client, RIGHT, ip="192.0.2.55")) == 200


# --------------------------------------------------------------------------- #
# Which addresses are known, and for how long
# --------------------------------------------------------------------------- #
def test_a_password_alone_does_not_make_a_2fa_accounts_address_known(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    """The challenge is not a sign-in: the address is remembered by /api/auth/2fa/verify, once the code is right."""
    _account(mock_cur)
    mock_cur.fetchone.return_value["totp_enabled"] = True
    valkey.setex = AsyncMock()  # type: ignore[attr-defined]  # the challenge's jti
    response = _login(test_client, RIGHT, ip="203.0.113.5")
    assert response.json()["requires_2fa"] is True  # type: ignore[attr-defined]
    assert valkey.live_hash(throttle.known_key(TEST_USER_ID)) == {}


def test_a_non_operator_on_the_admin_route_is_not_remembered(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur, admin=False)
    assert _code(_login(test_client, RIGHT, ip="203.0.113.6", path=ADMIN_LOGIN)) == 403
    assert valkey.live_hash(throttle.known_key(TEST_USER_ID)) == {}


@pytest.mark.parametrize("path", [USER_LOGIN, ADMIN_LOGIN])
def test_a_finished_sign_in_remembers_the_address(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey, path: str) -> None:
    _account(mock_cur, admin=True)
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP, path=path)) == 200
    assert list(valkey.live_hash(throttle.known_key(TEST_USER_ID))) == [throttle._known_field(TEST_USER_ID, OWNER_IP)]


def test_changing_the_password_under_attack_keeps_the_owner_signed_in_from_home(
    test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey, clock: Clock, auth_headers: dict[str, str]
) -> None:
    """The change forgets the old addresses but remembers the one it came from, so the held lock never bites."""
    _account(mock_cur)
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP)) == 200
    for i in range(throttle.ACCOUNT_FREE_FAILURES + 1):
        _login(test_client, "wrong", ip=f"203.0.113.{i}")
    assert _code(_login(test_client, RIGHT, ip="192.0.2.9")) == 429  # the stranger holds the account-wide lock
    valkey.setex = AsyncMock()  # type: ignore[attr-defined]  # the password_changed marker
    valkey.getdel = AsyncMock(return_value="1")  # type: ignore[attr-defined]
    limiter._storage.reset()
    changed = TestClient(test_client.app, client=(OWNER_IP, 50000)).post(
        "/api/auth/change-password", json={"current_password": RIGHT, "new_password": "cobalt-heron-lantern-42"}, headers=auth_headers
    )
    assert changed.status_code == 200
    assert list(valkey.live_hash(throttle.known_key(TEST_USER_ID))) == [throttle._known_field(TEST_USER_ID, OWNER_IP)]
    # (The mocked row keeps the old hash, so the "new" sign-in below still sends RIGHT.)
    for _ in range(3):
        clock.advance(600)
        _login(test_client, "wrong", ip="203.0.113.250")
        assert _code(_login(test_client, RIGHT, ip=OWNER_IP)) == 200


@pytest.mark.asyncio
async def test_a_known_address_is_a_stranger_again_after_a_password_change(valkey: FakeValkey) -> None:
    """The password change deletes ``login_known:{user}`` (api/routers/auth.py, api/admin_setup.py)."""
    await throttle.remember_address(valkey, TEST_USER_ID, OWNER_IP, None)
    assert await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID) is False
    await valkey.delete(throttle.known_key(TEST_USER_ID))
    assert await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID) is True


@pytest.mark.asyncio
async def test_a_known_address_unused_for_the_ttl_is_a_stranger_again(valkey: FakeValkey, clock: Clock) -> None:
    await throttle.remember_address(valkey, TEST_USER_ID, OWNER_IP, None)
    await throttle.remember_address(valkey, TEST_USER_ID, "198.51.100.8", None)
    clock.advance(throttle.KNOWN_ADDRESS_TTL_SECONDS - 10)
    await throttle.remember_address(valkey, TEST_USER_ID, "198.51.100.8", None)  # keeps the hash, not OWNER_IP's entry
    clock.advance(20)
    assert await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID) is True
    assert await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, "198.51.100.8", TEST_USER_ID) is False


@pytest.mark.asyncio
async def test_an_account_keeps_at_most_the_cap_of_known_addresses(valkey: FakeValkey, clock: Clock) -> None:
    for i in range(throttle.MAX_KNOWN_ADDRESSES + 5):
        await throttle.remember_address(valkey, TEST_USER_ID, f"100.64.0.{i}", None)
        clock.advance(1)
    fields = valkey.live_hash(throttle.known_key(TEST_USER_ID))
    assert len(fields) == throttle.MAX_KNOWN_ADDRESSES
    assert throttle._known_field(TEST_USER_ID, "100.64.0.0") not in fields  # the longest unused went first
    assert throttle._known_field(TEST_USER_ID, f"100.64.0.{throttle.MAX_KNOWN_ADDRESSES + 4}") in fields


@pytest.mark.asyncio
async def test_an_unknown_account_never_reads_a_real_accounts_known_addresses(valkey: FakeValkey) -> None:
    await throttle.remember_address(valkey, TEST_USER_ID, OWNER_IP, None)
    assert await throttle.reserve_attempt(valkey, "ghost@example.com", OWNER_IP, None) is True


@pytest.mark.asyncio
async def test_a_sign_in_that_raced_a_password_change_remembers_nothing(valkey: FakeValkey, clock: Clock) -> None:
    """Its credential was issued at or before the change's marker, so the token is refused and the address is not kept."""
    changed_at = clock.now
    valkey._set(f"password_changed:{TEST_USER_ID}", f"{changed_at:.6f}", 3600)
    await throttle.remember_address(valkey, TEST_USER_ID, "203.0.113.66", changed_at - 0.5)
    await throttle.remember_address(valkey, TEST_USER_ID, "203.0.113.67", changed_at)  # inclusive, like the token check
    await throttle.remember_address(valkey, TEST_USER_ID, "203.0.113.68", None)  # no iat: the oldest possible
    assert valkey.live_hash(throttle.known_key(TEST_USER_ID)) == {}
    await throttle.remember_address(valkey, TEST_USER_ID, OWNER_IP, changed_at + 0.000001)  # signed in after the change
    assert list(valkey.live_hash(throttle.known_key(TEST_USER_ID))) == [throttle._known_field(TEST_USER_ID, OWNER_IP)]


@pytest.mark.asyncio
async def test_an_unreadable_password_marker_refuses_to_remember(valkey: FakeValkey, clock: Clock) -> None:
    valkey._set(f"password_changed:{TEST_USER_ID}", "garbled", 3600)
    await throttle.remember_address(valkey, TEST_USER_ID, OWNER_IP, clock.now + 100)
    assert valkey.live_hash(throttle.known_key(TEST_USER_ID)) == {}


@pytest.mark.asyncio
async def test_remember_address_failing_open_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = MagicMock()
    broken.eval = AsyncMock(side_effect=ValkeyConnectionError("down"))
    monkeypatch.setattr(throttle, "_last_unavailable_warning", None)
    warnings: list[dict] = []
    monkeypatch.setattr(throttle.logger, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))
    await throttle.remember_address(broken, TEST_USER_ID, OWNER_IP, None)
    assert [w["action"] for w in warnings] == ["remember"]


# --------------------------------------------------------------------------- #
# Guessing stays limited
# --------------------------------------------------------------------------- #
def test_one_address_is_locked_after_its_free_failures(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur)
    assert [_code(_login(test_client, "wrong", ip="203.0.113.9")) for _ in range(throttle.FREE_FAILURES)] == [401] * throttle.FREE_FAILURES
    assert _code(_login(test_client, "wrong", ip="203.0.113.9")) == 401  # the failure that starts the lock still answers 401
    blocked = _login(test_client, "wrong", ip="203.0.113.9")
    assert _code(blocked) == 429
    assert 0 < int(blocked.headers["Retry-After"]) <= throttle.BASE_LOCK_SECONDS  # type: ignore[attr-defined]
    assert blocked.json()["detail"] == throttle.LOCKED_DETAIL  # type: ignore[attr-defined]
    # Even the right password is refused from that address while its lock holds...
    assert _code(_login(test_client, RIGHT, ip="203.0.113.9")) == 429
    # ...and the owner elsewhere is not touched by it.
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP)) == 200


def test_a_known_address_is_still_held_to_its_own_limit(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    """Sharing the owner's address (a NAT, a stolen laptop) does not lift the per-address limit."""
    _account(mock_cur)
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP)) == 200
    codes = [_code(_login(test_client, "wrong", ip=OWNER_IP)) for _ in range(throttle.FREE_FAILURES + 2)]
    assert codes == [401] * (throttle.FREE_FAILURES + 1) + [429]


@pytest.mark.parametrize("path", [USER_LOGIN, ADMIN_LOGIN])
def test_many_addresses_hit_the_account_wide_lock(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey, path: str) -> None:
    _account(mock_cur, admin=True)
    codes = [_code(_login(test_client, "wrong", ip=f"203.0.113.{i}", path=path)) for i in range(throttle.ACCOUNT_FREE_FAILURES + 3)]
    assert codes == [401] * (throttle.ACCOUNT_FREE_FAILURES + 1) + [429, 429]


def test_signing_in_from_new_addresses_never_spends_the_account_allowance(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    """A phone on a new carrier address every time: its successful sign-ins are taken back account-wide."""
    _account(mock_cur)
    for i in range(3 * throttle.ACCOUNT_FREE_FAILURES):
        assert _code(_login(test_client, RIGHT, ip=f"100.64.0.{i}")) == 200
    _, _, acct_fail, acct_lock = throttle._keys(TEST_USER_EMAIL, OWNER_IP)
    live = valkey.live_keys()
    assert live.get(acct_fail, "0") == "0"
    assert acct_lock not in live


@pytest.mark.asyncio
async def test_a_refund_never_creates_or_lowers_an_expired_counter(valkey: FakeValkey, clock: Clock) -> None:
    counted = await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID)
    clock.advance(throttle.COUNTER_TTL_SECONDS + 1)
    await throttle.record_success(valkey, TEST_USER_EMAIL, OWNER_IP, counted_account=counted)
    _, _, acct_fail, _ = throttle._keys(TEST_USER_EMAIL, OWNER_IP)
    assert acct_fail not in valkey.live_keys()


@pytest.mark.asyncio
async def test_guesses_an_hour_for_a_distributed_attacker(valkey: FakeValkey, clock: Clock) -> None:
    """The figures in api/login_throttle.py: 18 guesses in the first hour, then 4 an hour, from all addresses together.

    The attacker tries once a second, each try from an address never seen before. Only tries that reach the
    password check count as guesses.
    """
    per_hour: list[int] = []
    attempt = 0
    for _hour in range(4):
        reached = 0
        for _ in range(3600):
            attempt += 1
            try:
                await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, f"addr-{attempt}", TEST_USER_ID)
            except HTTPException:
                pass
            else:
                reached += 1
            clock.advance(1)
        per_hour.append(reached)
    assert per_hour == [18, 4, 4, 4]


@pytest.mark.asyncio
async def test_the_owner_signing_in_does_not_hand_strangers_a_fresh_allowance(valkey: FakeValkey) -> None:
    counted = await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID)
    await throttle.record_success(valkey, TEST_USER_EMAIL, OWNER_IP, counted_account=counted)
    await throttle.remember_address(valkey, TEST_USER_ID, OWNER_IP, None)
    for i in range(throttle.ACCOUNT_FREE_FAILURES):
        await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, f"203.0.113.{i}", TEST_USER_ID)
    # The owner signs in again from home: their own attempt is not counted account-wide, and nothing is cleared.
    counted = await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID)
    assert counted is False
    await throttle.record_success(valkey, TEST_USER_EMAIL, OWNER_IP, counted_account=counted)
    await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, "203.0.113.100", TEST_USER_ID)  # the attempt that starts the lock
    with pytest.raises(HTTPException) as exc:
        await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, "203.0.113.200", TEST_USER_ID)
    assert exc.value.status_code == 429


# --------------------------------------------------------------------------- #
# The trusted client address
# --------------------------------------------------------------------------- #
def test_a_forwarded_for_header_from_the_caller_is_not_the_address(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    """The app reads ``request.client.host`` only; Uvicorn rewrites it from the header for trusted proxies alone."""
    _account(mock_cur)
    codes = [
        _code(_login(test_client, "wrong", ip="203.0.113.50", headers={"X-Forwarded-For": f"192.0.2.{i}"})) for i in range(throttle.FREE_FAILURES + 2)
    ]
    assert codes == [401] * (throttle.FREE_FAILURES + 1) + [429]


def test_client_address_is_the_connection_peer_uvicorn_resolved() -> None:
    scope = {"type": "http", "client": ("198.51.100.7", 1234), "headers": [(b"x-forwarded-for", b"192.0.2.1")]}
    assert throttle.client_address(Request(scope)) == "198.51.100.7"


# --------------------------------------------------------------------------- #
# No oracle, nothing personal stored, success, outage
# --------------------------------------------------------------------------- #
def test_unknown_account_is_throttled_identically(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    mock_cur.fetchone = AsyncMock(return_value=None)
    codes = [_code(_login(test_client, "wrong", email="ghost@example.com", ip=f"10.1.0.{i}")) for i in range(throttle.ACCOUNT_FREE_FAILURES + 2)]
    assert codes == [401] * (throttle.ACCOUNT_FREE_FAILURES + 1) + [429]
    same_address = [_code(_login(test_client, "wrong", email="ghost2@example.com", ip="10.1.9.9")) for _ in range(throttle.FREE_FAILURES + 2)]
    assert same_address == [401] * (throttle.FREE_FAILURES + 1) + [429]
    blocked = _login(test_client, "wrong", email="ghost2@example.com", ip="10.1.9.9")
    assert blocked.json()["detail"] == throttle.LOCKED_DETAIL  # type: ignore[attr-defined]
    assert "Retry-After" in blocked.headers  # type: ignore[attr-defined]


def test_valkey_holds_no_email_or_address(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur, email="ghost@example.com")
    _login(test_client, "wrong", email="ghost@example.com", ip="203.0.113.77")
    _login(test_client, RIGHT, email="ghost@example.com", ip="203.0.113.78")
    assert valkey.data
    rendered = repr(valkey.data)
    assert "ghost" not in rendered and "203.0.113" not in rendered


def test_success_clears_the_address_counter_and_remembers_the_address(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur)
    for _ in range(throttle.FREE_FAILURES):
        _login(test_client, "wrong", ip=OWNER_IP)
    assert _code(_login(test_client, RIGHT, ip=OWNER_IP)) == 200
    pair_fail, pair_lock, acct_fail, _ = throttle._keys(TEST_USER_EMAIL, OWNER_IP)
    live = valkey.live_keys()
    assert pair_fail not in live and pair_lock not in live
    known = throttle.known_key(TEST_USER_ID)
    assert valkey.live_hash(known) == {throttle._known_field(TEST_USER_ID, OWNER_IP): str(valkey.clock.now)}
    assert valkey.expires[known] - valkey.clock.now == throttle.KNOWN_ADDRESS_TTL_SECONDS
    # Account-wide, the success took back only its own attempt: the earlier failures still count.
    assert live[acct_fail] == str(throttle.FREE_FAILURES)
    # Counting starts over for the address: three more failures do not lock it.
    for _ in range(throttle.FREE_FAILURES):
        assert _code(_login(test_client, "wrong", ip=OWNER_IP)) == 401


def test_other_accounts_are_unaffected(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur)
    for _ in range(throttle.ACCOUNT_FREE_FAILURES + 2):
        _login(test_client, "wrong", email="victim@example.com")
    assert _code(_login(test_client, RIGHT, email=TEST_USER_EMAIL)) == 200


def test_valkey_down_fails_open_like_the_per_address_limiter(test_client: TestClient, mock_cur: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    """The per-address limiter lives in process memory and never blocks sign-in on a store outage; neither does this.

    A full noeviction Valkey rejects the throttle's writes but still answers the revocation reads every
    request makes, so the token sign-in issues is usable and sign-in goes ahead. (With Valkey unreachable
    altogether, no token could be used, and sign-in is a 503: tests/test_dependency_outage.py.)
    """
    broken = MagicMock()
    for name in ("eval", "delete", "set", "pfadd", "expire", "pfcount"):
        setattr(broken, name, AsyncMock(side_effect=OutOfMemoryError("OOM command not allowed")))
    broken.get = AsyncMock(return_value=None)
    monkeypatch.setattr(auth_router, "_valkey", broken)
    _account(mock_cur)
    assert _code(_login(test_client, "wrong")) == 401  # failure path still answers 401, not 500
    assert _code(_login(test_client, RIGHT)) == 200


def test_outage_warning_is_rate_limited_and_leaks_nothing(test_client: TestClient, mock_cur: AsyncMock, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = MagicMock()
    for name in ("eval", "delete", "set", "pfadd", "expire", "pfcount"):
        setattr(broken, name, AsyncMock(side_effect=ValkeyConnectionError("down")))
    monkeypatch.setattr(auth_router, "_valkey", broken)
    monkeypatch.setattr(throttle, "_last_unavailable_warning", None)
    warnings: list[dict] = []
    monkeypatch.setattr(throttle.logger, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))
    _account(mock_cur)
    for _ in range(5):
        _login(test_client, "wrong")
    assert len(warnings) == 1
    assert warnings[0]["alert"] == "login_throttle_unavailable"
    rendered = repr(warnings)
    assert TEST_USER_EMAIL not in rendered and "wrong" not in rendered and "10.0.0.1" not in rendered


@pytest.mark.asyncio
async def test_record_success_failing_open_is_reported(monkeypatch: pytest.MonkeyPatch) -> None:
    broken = MagicMock()
    broken.delete = AsyncMock(side_effect=ValkeyConnectionError("down"))
    monkeypatch.setattr(throttle, "_last_unavailable_warning", None)
    warnings: list[dict] = []
    monkeypatch.setattr(throttle.logger, "warning", lambda event, **kw: warnings.append({"event": event, **kw}))
    await throttle.record_success(broken, TEST_USER_EMAIL, OWNER_IP, counted_account=True)
    assert [w["action"] for w in warnings] == ["success"]


@pytest.mark.asyncio
async def test_throttle_is_a_no_op_without_valkey() -> None:
    assert await throttle.reserve_attempt(None, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID) is False
    assert await throttle.record_success(None, TEST_USER_EMAIL, OWNER_IP, counted_account=True) is None
    assert await throttle.remember_address(None, TEST_USER_ID, OWNER_IP, None) is None


# --------------------------------------------------------------------------- #
# Atomicity
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_parallel_burst_from_one_address_gets_no_more_than_the_free_failures_through(valkey: FakeValkey) -> None:
    """The race the first version had: a burst checked the lock before any failure was recorded, so all of it passed."""
    reached_password_check = 0

    async def attempt() -> None:
        nonlocal reached_password_check
        try:
            await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, "203.0.113.1", TEST_USER_ID)
        except HTTPException:
            return
        await asyncio.sleep(0)  # the (slow) password check; the attempt is wrong
        reached_password_check += 1

    await asyncio.gather(*(attempt() for _ in range(50)))
    assert reached_password_check == throttle.FREE_FAILURES + 1  # the free ones plus the one that starts the lock


@pytest.mark.asyncio
async def test_parallel_burst_from_many_addresses_gets_no_more_than_the_account_allowance_through(valkey: FakeValkey) -> None:
    reached_password_check = 0

    async def attempt(i: int) -> None:
        nonlocal reached_password_check
        try:
            await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, f"203.0.{i // 250}.{i % 250}", TEST_USER_ID)
        except HTTPException:
            return
        await asyncio.sleep(0)
        reached_password_check += 1

    await asyncio.gather(*(attempt(i) for i in range(500)))
    assert reached_password_check == throttle.ACCOUNT_FREE_FAILURES + 1


@pytest.mark.asyncio
async def test_attempts_are_counted_before_the_password_is_checked(valkey: FakeValkey) -> None:
    await throttle.reserve_attempt(valkey, TEST_USER_EMAIL, OWNER_IP, TEST_USER_ID)
    pair_fail, _, acct_fail, _ = throttle._keys(TEST_USER_EMAIL, OWNER_IP)
    assert valkey.data == {pair_fail: "1", acct_fail: "1"}


def test_reserve_script_checks_both_locks_before_it_counts() -> None:
    script = throttle._RESERVE_ATTEMPT
    body = script[script.index("local pair_unlock") :]
    assert body.index("KEYS[2]") < body.index("KEYS[5]") < body.index("KEYS[4]") < body.index("lock_after(KEYS[1]")
    assert "'EX'" in script


def test_unlock_targets_cover_every_lock_and_counter_of_the_account() -> None:
    exact, patterns = throttle.unlock_targets(" User@Example.com ")
    pair_fail, pair_lock, acct_fail, acct_lock = throttle._keys("user@example.com", OWNER_IP)
    assert set(exact) == {acct_fail, acct_lock}
    import fnmatch

    assert any(fnmatch.fnmatchcase(pair_fail, p) for p in patterns)
    assert any(fnmatch.fnmatchcase(pair_lock, p) for p in patterns)
    assert not any(fnmatch.fnmatchcase(throttle.known_key(TEST_USER_ID), p) for p in patterns)


# --------------------------------------------------------------------------- #
# Hash upgrades on sign-in (unchanged behaviour, still covered)
# --------------------------------------------------------------------------- #
def test_login_upgrades_a_legacy_hash(monkeypatch: pytest.MonkeyPatch, test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    import hashlib
    import os

    import api.auth as auth

    monkeypatch.setattr(auth, "_HASH_ITERATIONS", 150_000)  # above the legacy 100,000, as production is
    salt = os.urandom(32)
    legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", b"old-password-12", salt, 100_000).hex()
    mock_cur.fetchone = AsyncMock(return_value=make_sample_user_row(hashed_password=legacy))
    mock_cur.execute.reset_mock()
    assert _code(_login(test_client, "old-password-12")) == 200
    updates = [c for c in mock_cur.execute.call_args_list if "UPDATE users SET hashed_password" in str(c.args[0])]
    assert len(updates) == 1
    new_hash, _user_id, old_hash = updates[0].args[1]
    assert old_hash == legacy
    assert new_hash.startswith("pbkdf2_sha256$")
    assert _verify_password("old-password-12", new_hash)
    assert "password_changed_at" not in str(updates[0].args[0])


def test_a_current_hash_is_not_rewritten(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur)
    mock_cur.execute.reset_mock()
    assert _code(_login(test_client, RIGHT)) == 200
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
    assert _code(_login(test_client, "old-password-12")) == 200


def test_admin_login_upgrades_a_legacy_hash(
    monkeypatch: pytest.MonkeyPatch, test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey
) -> None:
    import hashlib
    import os

    import api.auth as auth
    from tests.test_admin_endpoints import _make_admin_row

    monkeypatch.setattr(auth, "_HASH_ITERATIONS", 150_000)  # above the legacy 100,000, as production is
    salt = os.urandom(32)
    legacy = salt.hex() + ":" + hashlib.pbkdf2_hmac("sha256", b"admin-pass-long-1", salt, 100_000).hex()
    row = _make_admin_row()
    row["hashed_password"] = legacy
    mock_cur.fetchone = AsyncMock(return_value=row)
    mock_cur.execute.reset_mock()
    assert _code(_login(test_client, "admin-pass-long-1", email=row["email"], path=ADMIN_LOGIN)) == 200
    updates = [c for c in mock_cur.execute.call_args_list if "UPDATE users SET hashed_password" in str(c.args[0])]
    assert len(updates) == 1
    assert updates[0].args[1][2] == legacy
    assert updates[0].args[1][0].startswith("pbkdf2_sha256$")


# --------------------------------------------------------------------------- #
# Which address counts: IPv6 by its /64, IPv4-mapped as IPv4
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("198.51.100.7", "198.51.100.7"),
        ("2001:db8:1:2:aaaa:bbbb:cccc:dddd", "2001:db8:1:2::/64"),
        ("2001:db8:1:2:1111:2222:3333:4444", "2001:db8:1:2::/64"),
        ("2001:db8:1:3::1", "2001:db8:1:3::/64"),
        ("::ffff:198.51.100.7", "198.51.100.7"),
        ("fe80::1%eth0", "fe80::/64"),
        ("testclient", "testclient"),
    ],
)
def test_addresses_are_counted_by_their_unit(raw: str, expected: str) -> None:
    assert throttle.normalise_address(raw) == expected


def test_one_slash_64_gets_one_pair_schedule_not_one_per_address(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    """An attacker rotating through its /64 is one address to the pair limit (11 guesses, then 4 an hour)."""
    _account(mock_cur)
    codes = [_code(_login(test_client, "wrong", ip=f"2001:db8:1:2::{i:x}")) for i in range(1, throttle.FREE_FAILURES + 4)]
    assert codes == [401] * (throttle.FREE_FAILURES + 1) + [429, 429]


def test_a_different_slash_64_is_a_different_address(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur)
    codes = [_code(_login(test_client, "wrong", ip=f"2001:db8:1:{i:x}::1")) for i in range(1, throttle.FREE_FAILURES + 3)]
    assert codes == [401] * (throttle.FREE_FAILURES + 2)


def test_a_distributed_attacker_in_one_slash_64_gets_the_pair_schedule_only(
    test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey, clock: Clock
) -> None:
    """Rotating through one /64 reaches the password check 11 times in the first hour, then 4 an hour."""
    _account(mock_cur)
    per_hour: list[int] = []
    n = 0
    for _hour in range(4):
        reached = 0
        for _minute in range(60):
            n += 1
            reached += _code(_login(test_client, "wrong", ip=f"2001:db8:9:9::{n:x}")) == 401
            clock.advance(60)
        per_hour.append(reached)
    assert per_hour[0] == 11
    assert per_hour[1:] == [4, 4, 4]


def test_the_owner_changing_address_inside_their_slash_64_stays_known(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur)
    assert _code(_login(test_client, RIGHT, ip="2001:db8:5:5::1")) == 200
    for i in range(throttle.ACCOUNT_FREE_FAILURES + 2):
        _login(test_client, "wrong", ip=f"203.0.113.{i + 1}")
    assert _code(_login(test_client, RIGHT, ip="2001:db8:5:5:abcd:ef01:2345:6789")) == 200


def test_an_ipv4_mapped_address_is_the_ipv4_address(test_client: TestClient, mock_cur: AsyncMock, valkey: FakeValkey) -> None:
    _account(mock_cur)
    assert _code(_login(test_client, RIGHT, ip="198.51.100.9")) == 200
    for i in range(throttle.ACCOUNT_FREE_FAILURES + 2):
        _login(test_client, "wrong", ip=f"203.0.113.{i + 1}")
    assert _code(_login(test_client, RIGHT, ip="::ffff:198.51.100.9")) == 200


# --------------------------------------------------------------------------- #
# Sign-ins for many accounts from one address are reported, without personal data
# --------------------------------------------------------------------------- #
@pytest.mark.asyncio
async def test_many_accounts_from_one_address_are_reported_without_personal_data(
    valkey: FakeValkey, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    events: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(throttle, "logger", SimpleNamespace(warning=lambda msg, **kw: events.append((msg, kw))))
    monkeypatch.setattr(throttle, "_last_shared_warning", None)
    for i in range(throttle.SHARED_ADDRESS_ACCOUNTS + 5):
        await throttle.reserve_attempt(valkey, f"person{i}@example.com", "192.0.2.77", None)
    assert events, "expected a login_shared_address warning"
    assert len(events) == 1  # rate limited
    assert events[0][1]["alert"] == "login_shared_address"
    assert events[0][1]["accounts_this_hour"] >= throttle.SHARED_ADDRESS_ACCOUNTS
    rendered = repr(events) + repr(valkey.data) + repr(valkey.hashes) + repr(valkey.sets) + repr(list(valkey.expires))
    assert "example.com" not in rendered
    assert "192.0.2.77" not in rendered


@pytest.mark.asyncio
async def test_one_account_or_few_accounts_from_one_address_are_not_reported(valkey: FakeValkey, monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[object] = []
    monkeypatch.setattr(throttle, "logger", SimpleNamespace(warning=lambda _msg, **kw: events.append(kw)))
    monkeypatch.setattr(throttle, "_last_shared_warning", None)
    for i in range(30):
        await throttle.reserve_attempt(valkey, f"person{i % (throttle.SHARED_ADDRESS_ACCOUNTS - 1)}@example.com", "192.0.2.78", None)
    assert events == []


@pytest.mark.asyncio
async def test_the_shared_address_count_starts_over_each_hour(valkey: FakeValkey, clock: Clock) -> None:
    for i in range(3):
        await throttle.observe_address(valkey, f"p{i}@example.com", "192.0.2.79")
    clock.advance(throttle.SHARED_ADDRESS_WINDOW_SECONDS)
    assert await throttle.observe_address(valkey, "p9@example.com", "192.0.2.79") == 1


@pytest.mark.asyncio
async def test_observing_never_fails_a_sign_in_when_valkey_is_down() -> None:
    broken = MagicMock()
    broken.pfadd = AsyncMock(side_effect=ValkeyConnectionError("down"))
    assert await throttle.observe_address(broken, "a@example.com", "192.0.2.1") == 0
    assert await throttle.observe_address(None, "a@example.com", "192.0.2.1") == 0


@pytest.mark.asyncio
async def test_after_the_upgrade_ipv4_entries_still_match_and_full_ipv6_entries_do_not(valkey: FakeValkey, clock: Clock) -> None:
    """Known addresses an older release stored: an IPv4 one is the same string, so it still matches; a full IPv6
    one was hashed as written and matches nothing until the next sign-in from there stores the /64."""
    user = "00000000-0000-0000-0000-000000000042"
    for stored in ("198.51.100.7", "2001:db8:5:5:abcd:ef01:2345:6789"):
        await valkey.eval(
            throttle._REMEMBER_ADDRESS, 2, throttle.known_key(user), "pw", throttle._known_field(user, stored), clock.now, 10_000.0, 50, clock.now
        )
    known = valkey.live_hash(throttle.known_key(user))
    assert throttle._known_field(user, throttle.normalise_address("198.51.100.7")) in known
    assert throttle._known_field(user, throttle.normalise_address("2001:db8:5:5:abcd:ef01:2345:6789")) not in known
