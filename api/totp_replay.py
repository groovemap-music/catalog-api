"""TOTP replay protection: each time step is accepted at most once per user (RFC 6238 §5.2, gm-catalog-api-t0dz).

A six-digit code stays valid for its whole ±1-step window (about 90 s), so before this a code that had
just signed someone in could be sent again, for a second challenge token or by someone who saw it, and
be accepted. Every path that ACCEPTS a TOTP code now claims the code's time step here, and a step is
only accepted if it is strictly greater than the last one accepted for that user.

The last accepted step lives in the session (auth) Valkey under ``totp:last_step:<user id>``. One Lua
script reads it, compares and writes it, so two concurrent requests with the same code cannot both win:
Valkey runs a script atomically, and the second one sees the step the first one stored. The key expires
after :data:`TOTP_STEP_TTL_SECONDS`, which is longer than any code that could still verify stays valid,
so letting it lapse never readmits a used code.

Valkey being unreachable (or full) fails CLOSED: the script's error propagates and becomes the 503 that
:mod:`api.dependency_errors` sends, so no code is accepted and no token is issued. No Valkey configured
at all is a 503 too.

Residual risk, accepted for now: the store is Valkey, not the users row. A FLUSHALL/FLUSHDB or a failover
to a replica that missed the write, inside the ~90 s a code stays valid, forgets the step and could admit
one replay of a code used just before. A durable ``users.totp_last_step`` column (database-schema) would
close that and is the planned follow-up.

Nothing here logs a code, a secret or a step; the key carries only the user id.
"""

from __future__ import annotations

from typing import Any, Final

from fastapi import HTTPException, status

from api.auth import TOTP_INTERVAL_SECONDS, TOTP_VALID_WINDOW, match_totp_step
from api.valkey_keys import valkey_key


TOTP_STEP_TTL_SECONDS: Final = (TOTP_VALID_WINDOW * 2 + 1) * TOTP_INTERVAL_SECONDS + 30
"""How long the last accepted step is kept: the whole window a code can verify in, plus a margin."""

# KEYS[1] = the user's last-step key; ARGV[1] = the matched step; ARGV[2] = TTL in seconds.
# Returns 1 when the step was newer than the stored one (and is now stored), 0 when it was not.
CLAIM_STEP_SCRIPT: Final = """
local stored = redis.call('GET', KEYS[1])
if stored and tonumber(stored) >= tonumber(ARGV[1]) then
    return 0
end
redis.call('SET', KEYS[1], ARGV[1], 'EX', tonumber(ARGV[2]))
return 1
"""


def step_key(user_id: str) -> str:
    """The Valkey key holding ``user_id``'s last accepted TOTP step."""
    return valkey_key(f"totp:last_step:{user_id}")


def _require_valkey(valkey: Any) -> Any:
    if valkey is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Service not ready")
    return valkey


async def claim_totp_step(valkey: Any, user_id: str, step: int) -> bool:
    """Atomically record ``step`` as ``user_id``'s last accepted step; False if it is not newer than the stored one."""
    result = await _require_valkey(valkey).eval(CLAIM_STEP_SCRIPT, 1, step_key(user_id), str(step), str(TOTP_STEP_TTL_SECONDS))
    return int(result) == 1


async def accept_totp_code(valkey: Any, user_id: str, secret: str, code: str) -> bool:
    """True only for a code that matches ``secret`` now AND whose time step has not been accepted before.

    A wrong code, a replayed code and a code older than the last accepted one all return False, so
    callers answer them with the same invalid-code error and never reveal which it was.
    """
    _require_valkey(valkey)
    step = match_totp_step(secret, code)
    if step is None:
        return False
    return await claim_totp_step(valkey, user_id, step)


async def forget_totp_steps(valkey: Any, user_id: str) -> None:
    """Drop the stored step when a NEW secret is provisioned, so its first code is not refused as old.

    Only call this once no live secret remains (2FA is not enabled): the old secret's codes are dead.
    """
    await _require_valkey(valkey).delete(step_key(user_id))
