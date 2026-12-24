"""Per-account failed-login throttle with exponential backoff.

The per-address limit (``@limiter.limit`` on the login route) does nothing against one account
attacked from many addresses. This counts failures per submitted email instead, in Valkey (the
app's shared store for account-level security state, so it holds across workers and restarts).

* The key is a hash of the normalised email, so an unknown account is throttled exactly like a
  real one: the 429 never reveals whether the account exists, and no email is stored in Valkey.
* The first ``FREE_FAILURES`` wrong passwords cost nothing. Each later one locks the account for
  twice as long as the last (``BASE_LOCK_SECONDS`` doubling, capped at ``MAX_LOCK_SECONDS``).
* A success clears the counter and any lock. An idle counter expires after ``COUNTER_TTL_SECONDS``.
* Valkey being unavailable fails open (a rate-limited warning): sign-in keeps working under the per-address limit.
  A throttle that took login down with Valkey would be a worse outage than the gap it closes.

Nothing here logs the email, the password or the hash.
"""

from __future__ import annotations

import hashlib
import math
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


async def raise_if_locked(valkey: Any, email: str) -> None:
    """Raise the 429 (with ``Retry-After``) when ``email`` is inside a lock window."""
    if valkey is None:
        return
    try:
        until = await valkey.get(_lock_key(email))
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("check")
        return
    if not until:
        return
    try:
        remaining = math.ceil(float(until) - time.time())
    except TypeError, ValueError:
        return
    if remaining > 0:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=LOCKED_DETAIL,
            headers={"Retry-After": str(remaining)},
        )


async def record_failure(valkey: Any, email: str) -> None:
    """Count one wrong password for ``email`` and start or extend its lock."""
    if valkey is None:
        return
    try:
        failures = int(await valkey.incr(_fail_key(email)))
        await valkey.expire(_fail_key(email), COUNTER_TTL_SECONDS)
        delay = lock_seconds(failures)
        if delay:
            await valkey.setex(_lock_key(email), delay, str(time.time() + delay))
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("record")


async def reset(valkey: Any, email: str) -> None:
    """Clear the counter and any lock after a successful sign-in."""
    if valkey is None:
        return
    try:
        await valkey.delete(_fail_key(email), _lock_key(email))
    except VALKEY_UNAVAILABLE_ERRORS:
        _warn_unavailable("reset")
