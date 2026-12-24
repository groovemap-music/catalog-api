"""Per-account failed-login throttle with exponential backoff.

The per-address limit (``@limiter.limit`` on the login route) does nothing against one account
attacked from many addresses. This counts failures per submitted email instead, in Valkey (the
app's shared store for account-level security state, so it holds across workers and restarts).

* The key is a hash of the normalised email, so an unknown account is throttled exactly like a
  real one: the 429 never reveals whether the account exists, and no email is stored in Valkey.
* Attempts are counted atomically BEFORE the password is checked (``reserve_attempt``), so parallel guesses
  cannot slip past a lock that has not landed yet. The first ``FREE_FAILURES`` wrong passwords cost nothing. Each later one locks the account for
  twice as long as the last (``BASE_LOCK_SECONDS`` doubling, capped at ``MAX_LOCK_SECONDS``).
* A success clears the counter and any lock. An idle counter expires after ``COUNTER_TTL_SECONDS``.
* Valkey being unavailable fails open (a rate-limited warning): sign-in keeps working under the per-address limit.
  A throttle that took login down with Valkey would be a worse outage than the gap it closes.

Nothing here logs the email, the password or the hash.
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

import structlog
from fastapi import HTTPException, status

from api.valkey_errors import VALKEY_UNAVAILABLE_ERRORS
from api.valkey_keys import valkey_key


logger = structlog.get_logger(__name__)

FREE_FAILURES = 3
BASE_LOCK_SECONDS = 30
MAX_LOCK_SECONDS = 900
COUNTER_TTL_SECONDS = 3600

# An outage that silently disables the throttle must be visible, but not once per login attempt.
UNAVAILABLE_WARNING_INTERVAL_SECONDS = 60.0
_last_unavailable_warning: float | None = None

LOCKED_DETAIL = "Too many failed sign-in attempts; try again later"


def _warn_unavailable(action: str) -> None:
    """Log that the throttle could not reach Valkey, at most once per interval. Carries no email, hash or address."""
    global _last_unavailable_warning
    now = time.monotonic()
    if _last_unavailable_warning is not None and now - _last_unavailable_warning < UNAVAILABLE_WARNING_INTERVAL_SECONDS:
        return
    _last_unavailable_warning = now
    logger.warning(
        "⚠️ Per-account login throttle cannot reach Valkey; failing open (per-address limit still applies)",
        alert="login_throttle_unavailable",
        action=action,
    )


def _digest(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()[:32]


def _lock_key(email: str) -> str:
    return valkey_key(f"login_lock:{_digest(email)}")


def _fail_key(email: str) -> str:
    return valkey_key(f"login_fail:{_digest(email)}")


def lock_seconds(failures: int) -> int:
    """How long the account is locked after its ``failures``-th consecutive failure (0 = not locked)."""
    over = failures - FREE_FAILURES
    if over <= 0:
        return 0
    return min(MAX_LOCK_SECONDS, BASE_LOCK_SECONDS << min(over - 1, 16))


# Check the lock, count this attempt, and start the next lock if the count calls for one, in ONE atomic step.
# Counting the attempt BEFORE the password is checked is what stops a parallel burst: the attempt that crosses
# the threshold sets the lock inside the script, so every attempt behind it is refused, and at most
# FREE_FAILURES + 1 attempts per lock ever reach the password check. (A check-then-count design lets a whole
# burst pass the check before the first failure is recorded.)
# KEYS: fail counter, lock. ARGV: now, free attempts, base lock s, max lock s, counter ttl s.
# Returns {1, seconds_left} when locked, else {0, attempts_so_far}.
_RESERVE_ATTEMPT = """
local unlock = tonumber(redis.call('GET', KEYS[2]) or '0')
local now = tonumber(ARGV[1])
if unlock > now then
  return {1, math.ceil(unlock - now)}
end
local n = redis.call('INCR', KEYS[1])
redis.call('EXPIRE', KEYS[1], tonumber(ARGV[5]))
local over = n - tonumber(ARGV[2])
if over > 0 then
  local d = tonumber(ARGV[3])
  local steps = math.min(over, 17)
  for _ = 2, steps do
    d = d * 2
  end
  d = math.min(d, tonumber(ARGV[4]))
  redis.call('SET', KEYS[2], tostring(now + d), 'EX', d)
end
return {0, n}
"""


async def reserve_attempt(valkey: Any, email: str) -> None:
    """Count one sign-in attempt for ``email``, or raise the 429 (with ``Retry-After``) when it is locked.

    Call it before the password is checked. A correct password then calls :func:`reset`; a wrong one needs
    nothing more, because the attempt is already counted.
    """
    if valkey is None:
        return
    try:
        locked, value = await valkey.eval(
            _RESERVE_ATTEMPT,
            2,
            _fail_key(email),
            _lock_key(email),
            time.time(),
            FREE_FAILURES,
            BASE_LOCK_SECONDS,
            MAX_LOCK_SECONDS,
            COUNTER_TTL_SECONDS,
        )
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("reserve")
        return
    if int(locked) == 1:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=LOCKED_DETAIL,
            headers={"Retry-After": str(max(1, int(value)))},
        )


async def reset(valkey: Any, email: str) -> None:
    """Clear the counter and any lock after a successful sign-in."""
    if valkey is None:
        return
    try:
        await valkey.delete(_fail_key(email), _lock_key(email))
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("reset")
