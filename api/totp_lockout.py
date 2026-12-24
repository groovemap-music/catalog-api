"""TOTP code verification behind the shared failed-attempt lockout.

Every login path that accepts a TOTP code (``/api/auth/2fa/verify`` and
``/api/admin/auth/login``) goes through :func:`check_totp_code`, so they share
one counter (``users.totp_failed_attempts`` / ``users.totp_locked_until``): five
wrong codes on either path lock both for 15 minutes.

A correct code is accepted only once (:mod:`api.totp_replay`): a replayed or older time step is
treated exactly like a wrong code, so it gets the same error and counts toward the lockout.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from common.query_debug import execute_sql
from fastapi import HTTPException, status
from psycopg.rows import dict_row

from api.auth import decrypt_totp_secret, get_totp_encryption_key
from api.totp_replay import accept_totp_code


TOTP_MAX_FAILED_ATTEMPTS = 5
TOTP_LOCK_MINUTES = 15

# Derive the lock from the freshly-computed value in the SAME statement, still
# holding the row lock. When a previous lock window has already elapsed
# (totp_locked_until is set but in the past — the gate let us through), the
# counter resets so each post-expiry window starts fresh instead of instantly
# re-locking at 5+1.
_RECORD_FAILURE_SQL = f"""
    UPDATE users
    SET totp_failed_attempts = CASE
            WHEN totp_locked_until IS NOT NULL AND totp_locked_until <= NOW() THEN 1
            ELSE COALESCE(totp_failed_attempts, 0) + 1
        END,
        totp_locked_until = CASE
            WHEN (CASE
                    WHEN totp_locked_until IS NOT NULL AND totp_locked_until <= NOW() THEN 1
                    ELSE COALESCE(totp_failed_attempts, 0) + 1
                  END) >= {TOTP_MAX_FAILED_ATTEMPTS}
                THEN NOW() + INTERVAL '{TOTP_LOCK_MINUTES} minutes'
            WHEN totp_locked_until IS NOT NULL AND totp_locked_until <= NOW()
                THEN NULL
            ELSE totp_locked_until
        END,
        updated_at = NOW()
    WHERE id = %s::uuid
    RETURNING totp_failed_attempts
"""  # noqa: S608  # nosec B608 — interpolates module constants only

_RESET_SQL = "UPDATE users SET totp_failed_attempts = 0, totp_locked_until = NULL, updated_at = NOW() WHERE id = %s::uuid"


@dataclass(frozen=True)
class TotpCheck:
    """The outcome of one TOTP attempt; at most one failure flag is set."""

    configured: bool = False
    locked: bool = False
    encryption_missing: bool = False
    code_ok: bool = False
    failed_attempts: int | None = None

    def raise_for_failure(self) -> None:
        """Raise the HTTP error for a failed attempt; return only when the code was correct."""
        if not self.configured:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="2FA not configured")
        if self.locked:
            raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail="Account temporarily locked due to failed 2FA attempts")
        if self.encryption_missing:
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Encryption not configured")
        if not self.code_ok:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid TOTP code")

    @property
    def failure_reason(self) -> str | None:
        """A short machine-readable reason for audit rows, or ``None`` on success."""
        if not self.configured:
            return "totp_not_configured"
        if self.locked:
            return "totp_locked"
        if self.encryption_missing:
            return "totp_encryption_missing"
        if not self.code_ok:
            return "totp_invalid"
        return None


async def check_totp_code(pool: Any, valkey: Any, user_id: str, code: str, encryption_master_key: str | None) -> TotpCheck:
    """Verify ``code`` for ``user_id`` under the shared lockout, recording a failure durably.

    The lockout GATE and the failed-attempt INCREMENT are atomic with each other:
    ``SELECT ... FOR UPDATE`` inside an explicit transaction takes a row lock that
    concurrent attempts for the SAME user serialize on, so the second attempt always
    observes the post-increment state (this repo's pool is autocommit, so a plain
    SELECT would hold no lock and N concurrent requests would each get a free guess).
    The transaction commits before the caller raises, so a failed or locked-out
    attempt is recorded even though the HTTP response is an error.

    "Correct" means correct AND not used before: the code's time step is claimed in ``valkey``
    (:func:`api.totp_replay.accept_totp_code`) while the row lock is held, and a step that is not newer
    than the last accepted one is a failure like any wrong code. Valkey being unreachable raises, the
    transaction rolls back, and nothing is accepted.

    A correct code does NOT reset the counter: the caller calls
    :func:`reset_totp_failures` once the rest of its login has succeeded.
    """
    configured = False
    locked = False
    encryption_missing = False
    code_ok = False
    failed_attempts: int | None = None
    async with pool.connection() as conn:
        await conn.set_autocommit(False)
        async with conn.transaction(), conn.cursor(row_factory=dict_row) as cur:
            await execute_sql(
                cur,
                "SELECT totp_secret, totp_failed_attempts, totp_locked_until FROM users WHERE id = %s::uuid FOR UPDATE",
                (user_id,),
            )
            user = await cur.fetchone()

            if user and user.get("totp_secret"):
                configured = True
                locked_until = user.get("totp_locked_until")
                if locked_until and locked_until.tzinfo is None:
                    locked_until = locked_until.replace(tzinfo=UTC)
                locked = bool(locked_until and locked_until > datetime.now(UTC))

            totp_key = get_totp_encryption_key(encryption_master_key) if configured and not locked else None
            if configured and not locked and not totp_key:
                encryption_missing = True

            if totp_key and user is not None:
                secret = decrypt_totp_secret(user["totp_secret"], totp_key)
                code_ok = await accept_totp_code(valkey, user_id, secret, code)
                if not code_ok:
                    await execute_sql(cur, _RECORD_FAILURE_SQL, (user_id,))
                    updated = await cur.fetchone()
                    failed_attempts = updated["totp_failed_attempts"] if updated else None

    return TotpCheck(
        configured=configured,
        locked=locked,
        encryption_missing=encryption_missing,
        code_ok=code_ok,
        failed_attempts=failed_attempts,
    )


async def reset_totp_failures(pool: Any, user_id: str) -> None:
    """Clear the failed-attempt counter and any lock after a successful 2FA login."""
    async with pool.connection() as conn, conn.cursor(row_factory=dict_row) as cur:
        await execute_sql(cur, _RESET_SQL, (user_id,))
