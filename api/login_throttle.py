"""Failed-login throttle with exponential backoff: per account and address, and per account.

The per-address limit (``@limiter.limit`` on the login routes) does nothing against one account attacked
from many addresses, and a lock on the account alone lets anyone who knows an email keep its owner out
(re-judge 2026-12-26 F2: four wrong guesses an hour from anywhere held the account, admin console
included). So failures are counted at two levels, in Valkey (the app's shared store for account-level
security state, so it holds across workers and restarts):

* **Account and address.** Every attempt counts against the pair (submitted email, client address). The
  first ``FREE_FAILURES`` wrong passwords cost nothing; each later one locks that pair for twice as long
  as the last (``BASE_LOCK_SECONDS`` doubling, capped at ``MAX_LOCK_SECONDS``). Guesses from other
  addresses never touch it.
* **Account-wide, for addresses the account has never signed in from.** Those attempts also count against
  the account, with a higher allowance (``ACCOUNT_FREE_FAILURES``) and the same doubling lock. While it is
  locked, only addresses the account has signed in from (a token was issued: after the password, the
  second factor and, on the admin route, the operator check) within ``KNOWN_ADDRESS_TTL_SECONDS`` get
  through, each still under its own pair limit. So a stranger spreading guesses over many addresses is held to the
  account-wide schedule, and the owner signs in from their own address all the same.

What a distributed attacker gets (many addresses, none the account has signed in from), counting only
attempts that reach the password check:

* before (lock on the email alone, 3 free): 11 guesses in the first hour, then 4 an hour, and the owner
  is locked out the whole time;
* after (10 free account-wide): 18 guesses in the first hour, then 4 an hour, and the owner is not locked
  out from an address they have signed in from. Each such address adds at most its own pair schedule
  (11, then 4 an hour), and only to an attacker who sends from it.

Both are the doubling schedule held at its 900 s cap: the counter lives an hour after the last counted
attempt, refused attempts are not counted, so a steady attacker never sees it reset.

The client address is ``request.client.host``, which Uvicorn rewrites from ``X-Forwarded-For`` only for
peers in ``FORWARDED_ALLOW_IPS`` (api/api.py), the same address the per-address limiter uses. A header a
caller sends directly is never read here.

* Counter and lock keys are named by SHA-256 digests of the normalised email (and of email plus address),
  so an unknown account is throttled exactly like a real one and the 429 never reveals whether the
  account exists. No email or address is stored in the clear; the digests are unkeyed, so they are
  pseudonymous, not anonymous, and the counters expire within the hour.
* The known addresses of an account are one hash, ``login_known:{user id}`` (field: a digest of user id
  and address, value: the last sign-in time), at most ``MAX_KNOWN_ADDRESSES`` fields. It is per-user state:
  a password change or reset (API or CLI) deletes it, so an address that signed in with the old password
  is a stranger again, and account erasure deletes it with the account's other Valkey keys.
* Attempts are counted atomically BEFORE the password is checked (``reserve_attempt``), so parallel guesses
  cannot slip past a lock that has not landed yet.
* A correct password clears the pair's counter and lock. Account-wide it takes back
  only its own attempt, so signing in from new addresses never spends the allowance, but it does not
  clear the counter: the owner signing in must not hand a stranger a fresh allowance. That counter
  expires an hour after its last counted attempt, and ``catalog-admin-setup --unlock EMAIL`` clears every
  lock of the account at once.
* Valkey being unavailable fails open (a rate-limited warning): sign-in keeps working under the per-address
  limit. A throttle that took login down with Valkey would be a worse outage than the gap it closes.

**Which address.** An IPv6 client changes its address within its /64 (privacy extensions), so the pair
limit and the known addresses use the /64, and an IPv4-mapped IPv6 address (``::ffff:a.b.c.d``) counts as
the IPv4 address (``client_address``). Effect on the distributed attacker above: one /64 is one address, so
it gets one pair schedule (11 guesses in the first hour, then 4 an hour) and not one per address it can
rotate through; it is still held to the account-wide schedule, which is unchanged. The owner's changing
address inside their /64 stays known. The per-address limiter (api/limiter.py) still keys on the full
address.

**Shared address.** All of this assumes each visitor's own address reaches this service. If a proxy in the
chain is not trusted, every visitor shares the proxy's address, and the per-address limit then locks
everybody out together. ``observe_address`` counts the distinct accounts attempted from one address in
the current hour (a Valkey HyperLogLog named by a digest of the address, holding only digests of the
accounts) and, from ``SHARED_ADDRESS_ACCOUNTS`` of them, logs ``alert=login_shared_address`` (at most once
a minute) with the count and no email, address or digest. See docs/admin-guide.md.

Nothing here logs the email, the password, the address or the hash.
"""

from __future__ import annotations

import hashlib
import ipaddress
import time
from typing import Any

import structlog
from fastapi import HTTPException, Request, status
from slowapi.util import get_remote_address

from api.auth import password_changed_key
from api.valkey_errors import VALKEY_UNAVAILABLE_ERRORS
from api.valkey_keys import valkey_key, valkey_pattern


logger = structlog.get_logger(__name__)

# Per account and address.
FREE_FAILURES = 3
# Per account, counting only addresses the account has never signed in from.
ACCOUNT_FREE_FAILURES = 10
BASE_LOCK_SECONDS = 30
MAX_LOCK_SECONDS = 900
COUNTER_TTL_SECONDS = 3600
# How long an address the account signed in from stays exempt from the account-wide lock.
KNOWN_ADDRESS_TTL_SECONDS = 90 * 24 * 3600
# The most addresses one account keeps as known; past it, the longest unused is forgotten.
MAX_KNOWN_ADDRESSES = 50

# An outage that silently disables the throttle must be visible, but not once per login attempt.
UNAVAILABLE_WARNING_INTERVAL_SECONDS = 60.0
_last_unavailable_warning: float | None = None

# Distinct accounts attempted from one address within an hour before it is reported as shared.
SHARED_ADDRESS_ACCOUNTS = 10
SHARED_ADDRESS_WINDOW_SECONDS = 3600
_last_shared_warning: float | None = None

LOCKED_DETAIL = "Too many failed sign-in attempts; try again later"


def _warn_unavailable(action: str) -> None:
    """Log that the throttle could not reach Valkey, at most once per interval. Carries no email, hash or address."""
    global _last_unavailable_warning
    now = time.monotonic()
    if _last_unavailable_warning is not None and now - _last_unavailable_warning < UNAVAILABLE_WARNING_INTERVAL_SECONDS:
        return
    _last_unavailable_warning = now
    logger.warning(
        "⚠️ Login throttle cannot reach Valkey; failing open (per-address limit still applies)",
        alert="login_throttle_unavailable",
        action=action,
    )


def _account_digest(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:32]


def _pair_digest(email: str, address: str) -> str:
    return hashlib.sha256(f"{email.strip().lower()}\n{address}".encode()).hexdigest()[:32]


def normalise_address(address: str) -> str:
    """The unit the throttle counts: an IPv6 address by its /64, an IPv4-mapped IPv6 address as IPv4.

    Anything that is not an IP address (a test client, a unix socket) is returned as it is.
    """
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def client_address(request: Request) -> str:
    """The trusted client address, normalised: ``request.client.host`` as Uvicorn's proxy-header handling left it."""
    return normalise_address(get_remote_address(request))


def _shared_key(address: str, now: float) -> str:
    bucket = int(now // SHARED_ADDRESS_WINDOW_SECONDS)
    return valkey_key(f"login_addr_accts:{bucket}:{hashlib.sha256(address.encode()).hexdigest()[:32]}")


async def observe_address(valkey: Any, email: str, address: str) -> int:
    """Note that ``email`` was attempted from ``address`` and report an address many accounts share.

    Returns the distinct accounts seen from the address this hour (0 when Valkey is unavailable). From
    ``SHARED_ADDRESS_ACCOUNTS`` it logs ``login_shared_address``, at most once a minute: either one source is
    spraying accounts, or a proxy between the clients and this service is not trusted and every visitor
    arrives as one address. Best effort: it never blocks or fails a sign-in.
    """
    global _last_shared_warning
    if valkey is None:
        return 0
    now = time.time()
    key = _shared_key(address, now)
    try:
        await valkey.pfadd(key, _account_digest(email))
        await valkey.expire(key, 2 * SHARED_ADDRESS_WINDOW_SECONDS)
        accounts = int(await valkey.pfcount(key))
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("observe")
        return 0
    if accounts >= SHARED_ADDRESS_ACCOUNTS:
        mono = time.monotonic()
        if _last_shared_warning is None or mono - _last_shared_warning >= UNAVAILABLE_WARNING_INTERVAL_SECONDS:
            _last_shared_warning = mono
            logger.warning(
                "⚠️ Many accounts sign in from one address: if this is not an attack, a proxy is not trusted "
                "(FORWARDED_ALLOW_IPS) and every visitor shares one address",
                alert="login_shared_address",
                accounts_this_hour=accounts,
                threshold=SHARED_ADDRESS_ACCOUNTS,
            )
    return accounts


def _keys(email: str, address: str) -> tuple[str, str, str, str]:
    """Pair counter, pair lock, account counter, account lock."""
    account = _account_digest(email)
    pair = _pair_digest(email, address)
    return (
        valkey_key(f"login_fail:{account}:{pair}"),
        valkey_key(f"login_lock:{account}:{pair}"),
        valkey_key(f"login_acct_fail:{account}"),
        valkey_key(f"login_acct_lock:{account}"),
    )


def known_key(user_id: str) -> str:
    """The hash of addresses ``user_id`` has signed in from. Deleted on password change and on erasure."""
    return valkey_key(f"login_known:{user_id}")


def _known_field(user_id: str, address: str) -> str:
    return hashlib.sha256(f"{user_id}\n{address}".encode()).hexdigest()[:32]


def _known_lookup(email: str, user_id: str | None, address: str) -> tuple[str, str]:
    """Key and field the reserve script reads. An unknown account reads a key that is never written."""
    if user_id is None:
        return valkey_key(f"login_known:{_account_digest(email)}"), _pair_digest(email, address)
    return known_key(user_id), _known_field(user_id, address)


def unlock_targets(email: str) -> tuple[list[str], list[str]]:
    """What clearing every lock of an account touches: exact keys, and SCAN globs for its per-address keys.

    Used by ``catalog-admin-setup --unlock``. Known addresses are kept: they are not a lock. The globs
    also match the account-only keys an older release wrote (``login_fail:{account}``).
    """
    account = _account_digest(email)
    exact = [valkey_key(f"login_acct_fail:{account}"), valkey_key(f"login_acct_lock:{account}")]
    patterns = [valkey_pattern(f"login_fail:{account}*"), valkey_pattern(f"login_lock:{account}*")]
    return exact, patterns


def lock_seconds(failures: int, free: int = FREE_FAILURES) -> int:
    """How long a counter locks after its ``failures``-th consecutive failure (0 = not locked)."""
    over = failures - free
    if over <= 0:
        return 0
    return min(MAX_LOCK_SECONDS, BASE_LOCK_SECONDS << min(over - 1, 16))


# Check both locks, count this attempt, and start the next lock where a count calls for one, in ONE atomic step.
# Counting the attempt BEFORE the password is checked is what stops a parallel burst: the attempt that crosses
# a threshold sets the lock inside the script, so every attempt behind it is refused, and at most
# free + 1 attempts per lock ever reach the password check. (A check-then-count design lets a whole burst
# pass the check before the first failure is recorded.)
# An address the account has signed in from within the known TTL (field ARGV[7] of hash KEYS[5] holds the last
# sign-in time) skips the account-wide lock and is not counted against it, so strangers cannot lock the owner
# out of their own address.
# KEYS: pair counter, pair lock, account counter, account lock, known-address hash.
# ARGV: now, pair free, account free, base lock s, max lock s, counter ttl s, known field, known ttl s.
# Returns {1, seconds_left} when locked, else {0, pair_attempts_so_far, 1 if counted account-wide else 0}.
_RESERVE_ATTEMPT = """
local now = tonumber(ARGV[1])
local function lock_after(counter, lock, free)
  local n = redis.call('INCR', counter)
  redis.call('EXPIRE', counter, tonumber(ARGV[6]))
  local over = n - free
  if over > 0 then
    local d = tonumber(ARGV[4])
    local steps = math.min(over, 17)
    for _ = 2, steps do
      d = d * 2
    end
    d = math.min(d, tonumber(ARGV[5]))
    redis.call('SET', lock, tostring(now + d), 'EX', d)
  end
  return n
end
local pair_unlock = tonumber(redis.call('GET', KEYS[2]) or '0')
if pair_unlock > now then
  return {1, math.ceil(pair_unlock - now)}
end
local known = tonumber(redis.call('HGET', KEYS[5], ARGV[7]) or '0') > now - tonumber(ARGV[8])
if not known then
  local account_unlock = tonumber(redis.call('GET', KEYS[4]) or '0')
  if account_unlock > now then
    return {1, math.ceil(account_unlock - now)}
  end
end
local n = lock_after(KEYS[1], KEYS[2], tonumber(ARGV[2]))
if not known then
  lock_after(KEYS[3], KEYS[4], tonumber(ARGV[3]))
  return {0, n, 1}
end
return {0, n, 0}
"""

# Take one attempt back from the account-wide counter (a success that was counted there). Never below zero,
# and never creates the key, so an expired counter stays gone. DECR keeps the counter's TTL.
# KEYS: account counter.
_REFUND_ACCOUNT_ATTEMPT = """
if tonumber(redis.call('GET', KEYS[1]) or '0') > 0 then
  redis.call('DECR', KEYS[1])
end
return 0
"""

# Remember an address as one the account signed in from: set its field to now, keep the hash for the known
# TTL, and keep at most ARGV[4] fields (drop stale ones, then the longest unused).
# Not when the sign-in's credential was issued at or before the account's last password change (the
# ``password_changed`` marker, the same inclusive test the token check makes): a sign-in that read the old
# hash while a change committed must not re-add an address the change just forgot. An unreadable marker
# counts as "now", so it refuses rather than grants.
# KEYS: known-address hash, password_changed marker. ARGV: field, now, known ttl s, max fields, issued at.
_REMEMBER_ADDRESS = """
local changed = redis.call('GET', KEYS[2])
if changed and tonumber(ARGV[5]) <= (tonumber(changed) or math.huge) then
  return 0
end
local now = tonumber(ARGV[2])
redis.call('HSET', KEYS[1], ARGV[1], tostring(now))
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[3]))
local limit = tonumber(ARGV[4])
if redis.call('HLEN', KEYS[1]) > limit then
  local all = redis.call('HGETALL', KEYS[1])
  local fresh = {}
  for i = 1, #all, 2 do
    if tonumber(all[i + 1]) <= now - tonumber(ARGV[3]) then
      redis.call('HDEL', KEYS[1], all[i])
    else
      table.insert(fresh, {all[i], tonumber(all[i + 1])})
    end
  end
  table.sort(fresh, function(a, b) return a[2] < b[2] end)
  for i = 1, #fresh - limit do
    redis.call('HDEL', KEYS[1], fresh[i][1])
  end
end
return 1
"""


async def reserve_attempt(valkey: Any, email: str, address: str, user_id: str | None) -> bool:
    """Count one sign-in attempt for ``email`` from ``address``, or raise the 429 (with ``Retry-After``) when locked.

    Call it before the password is checked, with :func:`client_address` and the id of the account the email
    names (None when there is none; it is answered the same). A correct password then calls
    :func:`record_success` with what this returned (whether the attempt was counted account-wide); a wrong
    one needs nothing more, because the attempt is already counted.
    """
    if valkey is None:
        return False
    await observe_address(valkey, email, address)
    known, field = _known_lookup(email, user_id, address)
    try:
        result = await valkey.eval(
            _RESERVE_ATTEMPT,
            5,
            *_keys(email, address),
            known,
            time.time(),
            FREE_FAILURES,
            ACCOUNT_FREE_FAILURES,
            BASE_LOCK_SECONDS,
            MAX_LOCK_SECONDS,
            COUNTER_TTL_SECONDS,
            field,
            KNOWN_ADDRESS_TTL_SECONDS,
        )
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("reserve")
        return False
    if int(result[0]) == 1:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=LOCKED_DETAIL,
            headers={"Retry-After": str(max(1, int(result[1])))},
        )
    return int(result[2]) == 1


async def record_success(valkey: Any, email: str, address: str, *, counted_account: bool) -> None:
    """After the right password: clear this address's counter and lock.

    ``counted_account`` is what :func:`reserve_attempt` returned; when true, this attempt is taken back from
    the account-wide counter, which is otherwise left as it is.
    """
    if valkey is None:
        return
    pair_fail, pair_lock, acct_fail, _ = _keys(email, address)
    try:
        await valkey.delete(pair_fail, pair_lock)
        if counted_account:
            await valkey.eval(_REFUND_ACCOUNT_ATTEMPT, 1, acct_fail)
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("success")


async def remember_address(valkey: Any, user_id: str, address: str, issued_at: float | None) -> None:
    """The account signed in from ``address`` (a token was issued): exempt it from the account-wide lock.

    ``issued_at`` is the issued token's ``iat``; a token a password change has already revoked remembers
    nothing (a missing ``iat`` counts as the oldest possible).
    """
    if valkey is None:
        return
    try:
        await valkey.eval(
            _REMEMBER_ADDRESS,
            2,
            known_key(user_id),
            password_changed_key(user_id),
            _known_field(user_id, address),
            time.time(),
            KNOWN_ADDRESS_TTL_SECONDS,
            MAX_KNOWN_ADDRESSES,
            issued_at if issued_at is not None else 0.0,
        )
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("remember")
